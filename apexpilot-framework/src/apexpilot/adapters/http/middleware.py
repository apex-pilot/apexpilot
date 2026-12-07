"""HTTP 中间件链：10 层固定槽位（架构 §7 / ADR-008）。

为什么是「槽位」而不是「一串自由拼装的中间件」：ADR-008 钉死的是**顺序**，其中两条
不是风格问题而是因果：

- ``Identity`` 必须早于 ``RateLimit`` / ``TenantContext`` / ``QuotaMeter``——后三者
  都要读「已解析出来的 user/tenant」，晚于它就只能拿客户端自称的值；
- ``UnifiedResponse`` 必须包住**全部**业务返回与异常。

第二条在实现上有个极易写反的地方，这里明确记下来：``UnifiedResponse`` 在语义上是
最内层（离业务最近），但**包装 send 的动作必须发生在最外层**。若把它摆在 app 隔壁，
外层中间件自己发出的 401 / 429 就不经过它，「包住全部异常」当场落空——而这类漏洞在
联调时表现为「有的错误是统一体、有的不是」，比完全没有统一体更难排查。

所以本模块把「层序」与「执行序」分开表达：:data:`LAYER_ORDER` 是文档里的逻辑顺序，
:func:`execution_order` 给出实际包装顺序，并有测试钉住两者关系。

三条刻意不做的事（都是为了不替宿主做决定）：

1. **不替宿主改响应体**：:class:`UnifiedResponseMiddleware` 只包 ``paths`` 显式列出的
   路径（``None`` 才表示全包）。统一响应是**对外契约**，一把开会让所有老客户端同时挂；
2. **不做跨进程幂等**：:class:`IdempotencyMiddleware` 是进程内表。多副本部署要宿主换成
   Redis 等共享存储——这里只保证「同一进程内同键只执行一次」；
3. **不在中间件里做业务判定**：权限规则、配额口径由 kernel 给，这里只调用。

纯 ASGI：所有层都通过包装 ``send`` 工作，**没有一层使用 BaseHTTPMiddleware 语义**
（那会把 ``http.response.body`` 攒齐再发，SSE 全废）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

from ...gateway.auth.errors import AuthError
from ...gateway.auth.ratelimit import RateLimitedError
from ...gateway.tenant.errors import TenantError
from ...gateway.tenant.models import TENANT_KEY
from .types import Response

if TYPE_CHECKING:  # 只用于类型标注：避免 adapters 在 import 期把 kernel 拉进来
    from ...gateway.auth import AuthGateway, RateLimiter
    from ...kernel.metering import Meter, Quota

__all__ = (
    "LAYER_ORDER",
    "AuditMiddleware",
    "CORSMiddleware",
    "IdempotencyMiddleware",
    "IdentityMiddleware",
    "Layer",
    "LayerMiddleware",
    "MiddlewareChain",
    "PRINCIPAL_KEY",
    "QuotaMeterMiddleware",
    "RateLimitMiddleware",
    "TENANT_KEY",
    "TRACE_ID_KEY",
    "TenantContextMiddleware",
    "TraceContextMiddleware",
    "UnifiedResponseMiddleware",
    "build_default_chain",
    "execution_order",
)

Message = dict[str, Any]
Scope = dict[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
CallNext = Callable[[Scope, Receive, Send], Awaitable[None]]

#: scope 里放跨层数据的键。ASGI 规范把 ``state`` 留给应用，这里沿用同一个 dict，
#: 不再另造一个键——两套状态容器迟早有人读错。
_STATE = "state"
#: 当前请求的 trace id。由 TraceContext 层写入，响应体与响应头都读它。
TRACE_ID_KEY = "apexpilot.trace_id"
#: 已认证身份（``kernel.policy.Principal``）。
PRINCIPAL_KEY = "apexpilot.principal"
# 当前租户的键名来自 ``gateway.tenant.models.TENANT_KEY``（文件顶部导入）：
# 网关与适配层必须用同一个字符串，各写一份的话，写错的那一边只会表现为
# 「租户上下文为空」，不会报错。

_TRACE_HEADER = "x-trace-id"
_TRACE_HEADER_FALLBACK = "x-request-id"
_IDEMPOTENCY_HEADER = "idempotency-key"

_log = logging.getLogger("apexpilot.adapters.http.middleware")
_audit_log = logging.getLogger("apexpilot.audit")


class Layer(str, Enum):
    """10 层槽位。**取值顺序即逻辑顺序**，改顺序等于改契约。"""

    TRACE_CONTEXT = "trace_context"
    SUBDOMAIN_PREVIEW = "subdomain_preview"
    CORS = "cors"
    IDEMPOTENCY = "idempotency"
    IDENTITY = "identity"
    TENANT_CONTEXT = "tenant_context"
    QUOTA_METER = "quota_meter"
    RATE_LIMIT = "rate_limit"
    AUDIT = "audit"
    UNIFIED_RESPONSE = "unified_response"


#: 架构 §7 的层序，逐字对应文档。测试断言它的内容，防止有人「顺手调一下」。
LAYER_ORDER: tuple[Layer, ...] = (
    Layer.TRACE_CONTEXT,
    Layer.SUBDOMAIN_PREVIEW,
    Layer.CORS,
    Layer.IDEMPOTENCY,
    Layer.IDENTITY,
    Layer.TENANT_CONTEXT,
    Layer.QUOTA_METER,
    Layer.RATE_LIMIT,
    Layer.AUDIT,
    Layer.UNIFIED_RESPONSE,
)


def execution_order(layers: Iterable[Layer] = ()) -> tuple[Layer, ...]:
    """实际包装顺序：``UnifiedResponse`` 提到最前，其余按逻辑序。

    语义上它最内（离业务最近），实现上必须最外（否则包不住外层中间件自己的错误）。
    两者的差异只在这里出现一次，其它地方一律只看这个函数。
    """
    present = set(layers)
    ordered = [layer for layer in LAYER_ORDER if layer in present]
    if Layer.UNIFIED_RESPONSE in ordered:
        ordered.remove(Layer.UNIFIED_RESPONSE)
        ordered.insert(0, Layer.UNIFIED_RESPONSE)
    return tuple(ordered)


# --------------------------------------------------------------------- scope 工具
def _state(scope: Scope) -> dict[str, Any]:
    """取（必要时新建）scope 上的状态字典。"""
    state = scope.get(_STATE)
    if not isinstance(state, dict):
        state = {}
        scope[_STATE] = state
    return state


def _header(scope: Scope, name: str) -> str | None:
    target = name.lower().encode("latin-1")
    for key, value in scope.get("headers", []):
        if key.lower() == target:
            return value.decode("latin-1")
    return None


def _bearer(scope: Scope) -> str | None:
    raw = _header(scope, "authorization")
    if not raw:
        return None
    parts = raw.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def _client_ip(scope: Scope) -> str:
    forwarded = _header(scope, "x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    real = _header(scope, "x-real-ip")
    return real.strip() if real else ""


def _method(scope: Scope) -> str:
    return str(scope.get("method", "GET")).upper()


def _path(scope: Scope) -> str:
    return str(scope.get("path", "/")) or "/"


def _clean_trace_id(raw: str | None) -> str | None:
    """过滤客户端带来的 trace id。

    回显之前必须过滤：响应头里出现 CR/LF 就是响应头注入，而 trace id 是
    **客户端完全可控**的输入。只放行十六进制与短横线，长度也卡住。
    """
    if not raw:
        return None
    candidate = raw.strip()
    if not 8 <= len(candidate) <= 64:
        return None
    if any(ch not in "0123456789abcdefABCDEF-" for ch in candidate):
        return None
    return candidate.lower()


def _headers_to_dict(headers: Iterable[tuple[bytes, bytes]]) -> dict[str, str]:
    return {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in headers}


def _dict_to_headers(headers: Mapping[str, str]) -> list[tuple[bytes, bytes]]:
    return [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()]


def _with_header(message: Message, name: str, value: str) -> Message:
    """在 ``http.response.start`` 上补一个头（已存在则覆盖）。"""
    headers = [
        (k, v) for k, v in message.get("headers", []) if k.decode("latin-1").lower() != name
    ]
    headers.append((name.encode("latin-1"), value.encode("latin-1")))
    return {**message, "headers": headers}


def _is_event_stream(headers: Mapping[str, str]) -> bool:
    return "text/event-stream" in headers.get("content-type", "").lower()


def _is_json(headers: Mapping[str, str]) -> bool:
    return "application/json" in headers.get("content-type", "").lower()


def _status_has_no_body(status: int) -> bool:
    return status in (204, 304) or status < 200


async def _emit(send: Send, response: Response) -> None:
    """把 :class:`Response` 发出去（含流式）。"""
    await send(
        {
            "type": "http.response.start",
            "status": response.status,
            "headers": _dict_to_headers(response.headers),
        }
    )
    if response.stream is not None:
        async for chunk in response.stream:
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        return
    await send({"type": "http.response.body", "body": response.body})


def _map_error(exc: BaseException) -> Response:
    """延迟导入 ``app.map_error``：app 要 import 本模块，模块级导入会成环。

    错误映射只应该有一份（双份迟早给出两套状态码），所以这里不复制实现。
    """
    from .app import map_error

    return map_error(exc)


# --------------------------------------------------------------------- 层基类
class LayerMiddleware:
    """一层中间件。子类只需实现 :meth:`handle`。"""

    layer: Layer

    async def handle(
        self, scope: Scope, receive: Receive, send: Send, call_next: CallNext
    ) -> None:  # pragma: no cover - 抽象
        raise NotImplementedError

    def __repr__(self) -> str:
        return f"{type(self).__name__}(layer={self.layer.value})"


# ------------------------------------------------------------------ 1. TraceContext
class TraceContextMiddleware(LayerMiddleware):
    """trace id 的生成、沿用与回显。

    ``x-trace-id`` 缺失时用 ``x-request-id`` 兜底（反向代理常只注入后者），
    两者都没有才新生成——沿用上游 id 是排障时能把两段日志接起来的唯一方式。
    """

    layer = Layer.TRACE_CONTEXT
    __slots__ = ()

    async def handle(
        self, scope: Scope, receive: Receive, send: Send, call_next: CallNext
    ) -> None:
        trace_id = (
            _clean_trace_id(_header(scope, _TRACE_HEADER))
            or _clean_trace_id(_header(scope, _TRACE_HEADER_FALLBACK))
            or uuid.uuid4().hex
        )
        _state(scope)[TRACE_ID_KEY] = trace_id

        async def _send(message: Message) -> None:
            if message.get("type") == "http.response.start":
                message = _with_header(message, _TRACE_HEADER, trace_id)
            await send(message)

        await call_next(scope, receive, _send)


# ------------------------------------------------------------------ 3. CORS
class CORSMiddleware(LayerMiddleware):
    """跨域。``origins`` 为空即不启用——默认放开等于把 SDK 变成开放代理。"""

    layer = Layer.CORS
    __slots__ = ("_credentials", "_exposed", "_headers", "_max_age", "_methods", "_origins")

    def __init__(
        self,
        origins: Sequence[str],
        *,
        allow_headers: Sequence[str] = ("authorization", "content-type", "idempotency-key"),
        allow_methods: Sequence[str] = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"),
        max_age: int = 600,
        allow_credentials: bool = True,
    ) -> None:
        self._origins = frozenset(origins)
        self._headers = ", ".join(allow_headers)
        self._methods = ", ".join(allow_methods)
        self._max_age = max_age
        self._credentials = allow_credentials
        #: 允许浏览器读取的响应头。不放它们出来，前端拿不到 trace id 与重放标记。
        self._exposed = "x-trace-id, x-idempotent-replay, x-request-id"

    async def handle(
        self, scope: Scope, receive: Receive, send: Send, call_next: CallNext
    ) -> None:
        origin = _header(scope, "origin")
        if not self._origins or not origin or origin not in self._origins:
            await call_next(scope, receive, send)
            return

        allow = {"access-control-allow-origin": origin, "vary": "origin"}
        if self._credentials:
            allow["access-control-allow-credentials"] = "true"

        if _method(scope) == "OPTIONS" and _header(scope, "access-control-request-method"):
            allow.update(
                {
                    "access-control-allow-methods": self._methods,
                    "access-control-allow-headers": _header(
                        scope, "access-control-request-headers"
                    )
                    or self._headers,
                    "access-control-max-age": str(self._max_age),
                    "access-control-expose-headers": self._exposed,
                }
            )
            await _emit(send, Response.empty(204, headers=allow))
            return

        async def _send(message: Message) -> None:
            if message.get("type") == "http.response.start":
                existing = _headers_to_dict(message.get("headers", []))
                merged = {**allow}
                if "access-control-expose-headers" not in existing:
                    merged["access-control-expose-headers"] = self._exposed
                # 响应已有 Vary 时合并而不是覆盖：覆盖会让缓存键丢掉原有维度
                if existing.get("vary") and "origin" not in existing["vary"].lower():
                    merged["vary"] = f"{existing['vary']}, origin"
                for key, value in merged.items():
                    message = _with_header(message, key, value)
            await send(message)

        await call_next(scope, receive, _send)


# ------------------------------------------------------------------ 4. Idempotency
@dataclass
class _IdempotentEntry:
    """一次幂等执行的结果。``done=False`` 表示正在执行。"""

    fingerprint: str
    expires_at: float
    status: int = 0
    headers: tuple[tuple[bytes, bytes], ...] = ()
    body: bytes = b""
    done: bool = False
    cacheable: bool = False


class IdempotencyMiddleware(LayerMiddleware):
    """同键只执行一次（进程内）。

    三个判断点：

    1. **只认显式 ``Idempotency-Key`` 头**，不拿 body 哈希兜底。body 哈希要先读完整个
       请求体，而读完就必须替下游重放 ``receive``——一旦重放实现有偏差，下游看到的是
       半个 body，故障现场极难还原。显式头的语义是客户端声明的，本来就更可靠。
    2. **键里带凭证指纹**。ADR-008 把 Idempotency 排在 Identity 之前，拿不到 subject；
       但只用 ``(method, path, key)`` 会让两个用户撞同一个键、拿到对方的响应。所以条目
       里存授权头摘要，不一致就不重放——既不越权，也不违反层序。
    3. **流式响应不缓存**。缓存 SSE 等于把它攒成一次性响应，与 C-T2 直接冲突；这类请求
       照样执行，只是不进入表（重放它没有意义，客户端要的是「新的推送」）。
    """

    layer = Layer.IDEMPOTENCY
    __slots__ = (
        "_clock",
        "_entries",
        "_max_body",
        "_max_entries",
        "_methods",
        "_ttl",
        "_wait",
    )

    def __init__(
        self,
        *,
        ttl: float = 300.0,
        max_entries: int = 1024,
        max_body_bytes: int = 64_000,
        wait_timeout: float = 10.0,
        methods: Sequence[str] = ("POST", "PUT", "PATCH"),
        clock: Callable[[], float] | None = None,
    ) -> None:
        if ttl <= 0:
            raise ValueError(f"ttl 必须为正数，当前为 {ttl!r}")
        if max_entries < 1:
            raise ValueError(f"max_entries 至少为 1，当前为 {max_entries!r}")
        self._ttl = ttl
        self._max_entries = max_entries
        self._max_body = max_body_bytes
        self._wait = wait_timeout
        self._methods = frozenset(m.upper() for m in methods)
        #: 可注入的时钟：TTL 行为必须能测，而 "睡 300 秒" 不是测试
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._entries: dict[tuple[str, str, str], _IdempotentEntry] = {}

    async def handle(
        self, scope: Scope, receive: Receive, send: Send, call_next: CallNext
    ) -> None:
        key = _header(scope, _IDEMPOTENCY_HEADER)
        if not key or _method(scope) not in self._methods:
            await call_next(scope, receive, send)
            return

        method, path = _method(scope), _path(scope)
        fingerprint = hashlib.sha256(
            (_header(scope, "authorization") or "").encode("utf-8")
        ).hexdigest()[:16]
        cache_key = (method, path, key)
        now = self._clock()
        self._prune(now)

        entry = self._entries.get(cache_key)
        if entry is not None and entry.fingerprint == fingerprint:
            if not entry.done:
                # 等首个请求结束。**不用 asyncio.Event**：宿主可能每个请求起一个新的
                # 事件循环（demo 的 asgi_server 就是），一个 loop 造出来的 Event 不能
                # 在另一个 loop 上 await，会抛 "bound to a different event loop"。
                # 短轮询没有这个问题，代价只是冲突路径上每 10ms 醒一次。
                deadline = time.monotonic() + self._wait
                while not entry.done and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                if not entry.done:
                    # 等不到就回 409：让客户端知道「你的意图已被受理」，
                    # 而不是又执行一遍
                    await _emit(
                        send,
                        Response.error(
                            409,
                            "idempotency_in_flight",
                            "同一 Idempotency-Key 的请求正在执行，稍后用同键重试即可取回结果",
                        ),
                    )
                    return
            if entry.cacheable:
                await _emit(
                    send,
                    Response(
                        status=entry.status,
                        body=entry.body,
                        headers={
                            **_headers_to_dict(entry.headers),
                            "x-idempotent-replay": "true",
                        },
                    ),
                )
                return
            # 首个请求失败或未缓存：让它自己执行，不重放错误
        elif entry is not None:
            _log.warning(
                "幂等键跨身份复用 key=%s path=%s，按新请求执行", key, path
            )

        entry = _IdempotentEntry(fingerprint=fingerprint, expires_at=now + self._ttl)
        self._entries[cache_key] = entry
        relay = _IdempotentSend(send, entry, self._max_body)
        try:
            await call_next(scope, receive, relay)
        finally:
            # 下游没发完（抛异常）也要把响应头送出去，否则连接会挂住等超时
            await relay.flush()
            entry.done = True

    def _prune(self, now: float) -> None:
        stale = [key for key, entry in self._entries.items() if entry.expires_at < now]
        for key in stale:
            del self._entries[key]
        if len(self._entries) < self._max_entries:
            return
        # dict 保持插入序：超上限就丢最早的那批
        overflow = len(self._entries) - self._max_entries + 1
        for key in list(self._entries)[:overflow]:
            del self._entries[key]

    @property
    def size(self) -> int:
        """当前表内条目数（观测用）。"""
        return len(self._entries)


class _IdempotentSend:
    """记录响应到幂等条目；遇到流式立刻退出记账并原样透传。"""

    __slots__ = ("_entry", "_max", "_mode", "_relay", "_start")

    def __init__(self, send: Send, entry: _IdempotentEntry, max_body: int) -> None:
        self._relay = send
        self._entry = entry
        self._max = max_body
        self._start: Message | None = None
        self._mode = "record"

    async def flush(self) -> None:
        """下游没发完（抛异常）时把攒着的响应头送出去，避免连接挂住等超时。"""
        if self._mode == "record" and self._start is not None:
            self._mode = "pass"
            start, self._start = self._start, None
            await self._relay(start)

    async def __call__(self, message: Message) -> None:
        kind = message.get("type")
        if self._mode == "pass":
            await self._relay(message)
            return
        if kind == "http.response.start":
            self._start = message
            self._entry.status = int(message.get("status", 0))
            self._entry.headers = tuple(message.get("headers", []))
            if _is_event_stream(_headers_to_dict(message.get("headers", []))):
                self._mode = "pass"
                await self._relay(message)
            return
        if kind != "http.response.body":
            await self._relay(message)
            return

        chunk = message.get("body", b"") or b""
        more = bool(message.get("more_body", False))
        if more or len(self._entry.body) + len(chunk) > self._max:
            # 分片超过一片就是流式（或超出可缓存上限）：记账作废，把攒下的先发出去
            self._mode = "pass"
            if self._start is not None:
                await self._relay(self._start)
                self._start = None
            await self._relay(message)
            return

        self._entry.body = chunk
        status = self._entry.status
        # 只有 2xx/3xx/4xx 值得重放：5xx 是可重试失败，缓存它等于把一次瞬时故障
        # 变成永久的结论
        self._entry.cacheable = 200 <= status < 500
        if self._start is not None:
            await self._relay(self._start)
            self._start = None
        await self._relay(message)


# ------------------------------------------------------------------ 5. Identity
class IdentityMiddleware(LayerMiddleware):
    """认证：凭证 → 身份，写进 ``scope.state``。

    **一个必须说清的取舍**：``AuthGateway.authenticate`` 内部已经按 ``sub`` 扣了一次
    限流令牌（W-4）。所以本层天然承担了一部分 RateLimit 职责。若同时另配
    :class:`RateLimitMiddleware` 且共用同一个 ``RateLimiter``，一个请求会被扣两次，
    额度腰斩且没人看得出来——这种错配由 :class:`MiddlewareChain` 在装配期拒绝。
    """

    layer = Layer.IDENTITY
    __slots__ = ("_auth", "_optional", "_public")

    def __init__(
        self,
        auth: Any,
        *,
        public_paths: Iterable[str] = (),
        optional: bool = False,
    ) -> None:
        if auth is None or not callable(getattr(auth, "authenticate", None)):
            raise TypeError("auth 必须提供 authenticate(token, *, ip) -> Principal")
        self._auth = auth
        self._public = frozenset(public_paths)
        self._optional = optional

    @property
    def limiter(self) -> Any:
        """底层限流器（可能为 ``None``）。给装配期校验用。"""
        return getattr(self._auth, "limiter", None)

    async def handle(
        self, scope: Scope, receive: Receive, send: Send, call_next: CallNext
    ) -> None:
        if _path(scope) in self._public:
            await call_next(scope, receive, send)
            return

        token = _bearer(scope)
        ip = _client_ip(scope)
        try:
            if self._optional:
                principal = self._auth.authenticate_optional(token, ip=ip)
            else:
                principal = self._auth.authenticate(token, ip=ip)
        except AuthError as exc:
            # 认证失败是正常业务分支：不打堆栈（打堆栈会把爆破尝试淹在噪声里）
            await _emit(send, _map_error(exc))
            return

        state = _state(scope)
        state[PRINCIPAL_KEY] = principal
        tenant_id = getattr(principal, "tenant_id", None)
        if tenant_id:
            state[TENANT_KEY] = tenant_id
        await call_next(scope, receive, send)


# ------------------------------------------------------------------ 6. TenantContext
class TenantContextMiddleware(LayerMiddleware):
    """把租户收敛成一个值（Q-12 的两种拓扑共用一套代码）。

    ``isolated`` 拓扑把租户写进 ``MemoryScope`` / storage 前缀；``shared`` 拓扑在
    业务表里带 ``tenant_id``。中间件只负责「当前请求属于哪个租户」，不猜业务怎么存。
    """

    layer = Layer.TENANT_CONTEXT
    __slots__ = ("_default", "_required", "_service")

    def __init__(
        self,
        *,
        default_tenant: str | None = None,
        required: bool = False,
        service: Any = None,
    ) -> None:
        self._default = default_tenant
        self._required = required
        #: 传了 ``TenantService`` 就走完整的「解析 + 目录校验 + 状态校验」；
        #: 不传则沿用旧行为（只信上游已写好的值）。两条路都留着，是因为
        #: 只做透传的部署（网关已解析完）不该被迫再查一次库。
        self._service = service

    async def handle(
        self, scope: Scope, receive: Receive, send: Send, call_next: CallNext
    ) -> None:
        state = _state(scope)
        if self._service is not None:
            await self._handle_with_service(scope, state, receive, send, call_next)
            return
        tenant = state.get(TENANT_KEY) or self._default
        if tenant:
            state[TENANT_KEY] = tenant
        elif self._required:
            await _emit(
                send,
                Response.error(
                    403,
                    "tenant_required",
                    "该接口必须携带租户身份，当前凭证里没有 tenant_id",
                ),
            )
            return
        await call_next(scope, receive, send)

    async def _handle_with_service(
        self,
        scope: Scope,
        state: dict[str, Any],
        receive: Receive,
        send: Send,
        call_next: CallNext,
    ) -> None:
        header = _header(scope, self._service.header_name) or ""
        try:
            self._service.attach(
                state,
                principal=state.get(PRINCIPAL_KEY),
                headers={self._service.header_name: header} if header else {},
                host=_header(scope, "host") or "",
            )
        except TenantError as exc:
            # 租户错误一律当业务分支：回 403 + 具体代号，不打堆栈。
            await _emit(send, Response.error(exc.status, exc.code, str(exc)))
            return
        await call_next(scope, receive, send)


# ------------------------------------------------------------------ 7. QuotaMeter
class QuotaMeterMiddleware(LayerMiddleware):
    """配额：请求前预判，请求后记账。

    只记「调用次数」这一维。token / 时长由模型网关和工具执行链自己记——中间件看不到
    一次请求内部到底花在哪，替它们估一个数反而是假账。
    """

    layer = Layer.QUOTA_METER
    __slots__ = ("_kind", "_meter", "_quota", "_record")

    def __init__(self, meter: Meter, quota: Quota, *, kind: str = "http", record: bool = True):
        if not callable(getattr(meter, "would_exceed", None)):
            raise TypeError("meter 必须提供 would_exceed(...)")
        self._meter = meter
        self._quota = quota
        self._kind = kind
        self._record = record

    async def handle(
        self, scope: Scope, receive: Receive, send: Send, call_next: CallNext
    ) -> None:
        state = _state(scope)
        principal = state.get(PRINCIPAL_KEY)
        user = getattr(principal, "subject_id", "") or ""
        tenant = str(state.get(TENANT_KEY) or "")
        path = _path(scope)

        reason = self._meter.would_exceed(
            self._quota, calls=1, kind=self._kind, name=path, tenant=tenant, user=user
        )
        if reason is not None:
            await _emit(send, Response.error(429, "quota_exceeded", reason))
            return

        if not self._record:
            await call_next(scope, receive, send)
            return

        status = {"code": 500}

        async def _send(message: Message) -> None:
            if message.get("type") == "http.response.start":
                status["code"] = int(message.get("status", 500))
            await send(message)

        try:
            await call_next(scope, receive, _send)
        finally:
            self._meter.record_usage(
                kind=self._kind,
                name=path,
                calls=1,
                ok=status["code"] < 500,
                tenant=tenant,
                user=user,
            )


# ------------------------------------------------------------------ 8. RateLimit
class RateLimitMiddleware(LayerMiddleware):
    """限流。键永远优先取身份（``sub``），没有身份才退化为 IP。

    用凭证做键等于刷新即绕过——这是架构 §6.3 点名的历史缺陷，不要「优化」回去。
    """

    layer = Layer.RATE_LIMIT
    __slots__ = ("_auth", "_limiter")

    def __init__(self, limiter: RateLimiter, *, auth: AuthGateway | None = None) -> None:
        if not callable(getattr(limiter, "allow", None)):
            raise TypeError("limiter 必须提供 allow(key)")
        self._limiter = limiter
        self._auth = auth

    @property
    def limiter(self) -> Any:
        return self._limiter

    def key_for(self, scope: Scope) -> str:
        principal = _state(scope).get(PRINCIPAL_KEY)
        if self._auth is not None:
            return self._auth.rate_key(principal, ip=_client_ip(scope))
        if principal is not None and not getattr(principal, "is_anonymous", False):
            return f"sub:{principal.subject_id}"
        return f"ip:{_client_ip(scope) or 'unknown'}"

    async def handle(
        self, scope: Scope, receive: Receive, send: Send, call_next: CallNext
    ) -> None:
        try:
            self._limiter.allow(self.key_for(scope))
        except RateLimitedError as exc:
            response = _map_error(exc)
            await _emit(
                send,
                Response(
                    status=response.status,
                    body=response.body,
                    headers={**response.headers, "x-ratelimit-remaining": "0"},
                ),
            )
            return
        await call_next(scope, receive, send)


# ------------------------------------------------------------------ 9. Audit
class AuditMiddleware(LayerMiddleware):
    """审计：只记元数据（谁、什么时候、调了什么、结果如何）。

    **不记请求体**。审计日志会被长期保留与批量导出，把 body 写进去等于把用户数据
    复制到一个没人清理的地方。
    """

    layer = Layer.AUDIT
    __slots__ = ("_slow_ms",)

    def __init__(self, *, slow_request_ms: float = 1000.0) -> None:
        self._slow_ms = slow_request_ms

    async def handle(
        self, scope: Scope, receive: Receive, send: Send, call_next: CallNext
    ) -> None:
        state = _state(scope)
        principal = state.get(PRINCIPAL_KEY)
        subject = getattr(principal, "subject_id", "") or "anonymous"
        status = {"code": 500}
        started = time.monotonic()

        async def _send(message: Message) -> None:
            if message.get("type") == "http.response.start":
                status["code"] = int(message.get("status", 500))
            await send(message)

        try:
            await call_next(scope, receive, _send)
        finally:
            elapsed_ms = (time.monotonic() - started) * 1000
            level = logging.WARNING if elapsed_ms >= self._slow_ms else logging.INFO
            _audit_log.log(
                level,
                "%s %s -> %s %.1fms subject=%s trace=%s",
                _method(scope),
                _path(scope),
                status["code"],
                elapsed_ms,
                subject,
                state.get(TRACE_ID_KEY, "-"),
            )


# ------------------------------------------------------------------ 10. UnifiedResponse
class UnifiedResponseMiddleware(LayerMiddleware):
    """统一响应体：把业务返回与异常包成 ``{code, message, data, trace_id}``。

    构成 C-T1~C-T4 的落点：

    ========  ===========================================================
    C-T1      纯 ASGI（包装 send），不依赖任何框架的 BaseHTTPMiddleware
    C-T2      ``text/event-stream`` 或出现第二个 body 分片 → 原样透传
    C-T3      非 ``http`` scope 直接放行（由 :class:`MiddlewareChain` 保证）
    C-T4      解析失败 / 超缓冲上限 → 降级透传，中间件不能自己变成单点故障
    ========  ===========================================================

    ``paths=None`` 表示包全部路径。**默认不在装配层自动全开**：统一响应是对外契约，
    改它等于改所有客户端的解析代码。
    """

    layer = Layer.UNIFIED_RESPONSE
    __slots__ = ("_max", "_paths", "_skip")

    def __init__(
        self,
        *,
        paths: Sequence[str] | None = None,
        skip_paths: Sequence[str] = (),
        max_buffer_bytes: int = 8_000_000,
    ) -> None:
        if max_buffer_bytes < 1:
            raise ValueError(f"max_buffer_bytes 至少为 1，当前为 {max_buffer_bytes!r}")
        self._paths = None if paths is None else frozenset(paths)
        self._skip = frozenset(skip_paths)
        self._max = max_buffer_bytes

    def applies_to(self, path: str) -> bool:
        if path in self._skip:
            return False
        return self._paths is None or path in self._paths

    async def handle(
        self, scope: Scope, receive: Receive, send: Send, call_next: CallNext
    ) -> None:
        if not self.applies_to(_path(scope)):
            await call_next(scope, receive, send)
            return
        relay = _UnifiedSend(scope, send, self._max)
        try:
            await call_next(scope, receive, relay)
        except Exception:
            # C-T4：包装层自己炸了，至少要把已经攒下的响应发出去，不能静默挂住连接
            await relay.abort()
            raise


class _UnifiedSend:
    """一次性响应缓冲后包装；判定为流式则立刻转透传。"""

    __slots__ = ("_body", "_max", "_mode", "_relay", "_scope", "_size", "_start")

    def __init__(self, scope: Scope, send: Send, max_buffer: int) -> None:
        self._scope = scope
        self._relay = send
        self._max = max_buffer
        self._start: Message | None = None
        self._body: list[bytes] = []
        self._size = 0
        self._mode = "buffer"

    async def abort(self) -> None:
        """把已缓冲的部分原样发出（降级），之后不再改写。"""
        if self._mode == "passthrough":
            return
        self._mode = "passthrough"
        if self._start is not None:
            await self._relay(self._start)
            self._start = None
        if self._body:
            payload = b"".join(self._body)
            self._body = []
            await self._relay(
                {"type": "http.response.body", "body": payload, "more_body": False}
            )

    async def __call__(self, message: Message) -> None:
        if self._mode == "passthrough":
            await self._relay(message)
            return

        kind = message.get("type")
        if kind == "http.response.start":
            headers = _headers_to_dict(message.get("headers", []))
            status = int(message.get("status", 200))
            if _is_event_stream(headers) or _status_has_no_body(status):
                self._mode = "passthrough"
                await self._relay(message)
                return
            self._start = message
            return

        if kind != "http.response.body":
            await self._relay(message)
            return

        chunk = message.get("body", b"") or b""
        more = bool(message.get("more_body", False))
        if more or self._size + len(chunk) > self._max:
            # 第二片 / 超上限：不缓冲，把已攒的按原样先发，后续逐片透传
            await self._switch_to_passthrough()
            await self._relay(message)
            return

        self._body.append(chunk)
        self._size += len(chunk)
        await self._flush()

    async def _switch_to_passthrough(self) -> None:
        self._mode = "passthrough"
        if self._start is not None:
            await self._relay(self._start)
            self._start = None

    async def _flush(self) -> None:
        start = self._start
        if start is None:
            # 没有 start 就来 body：下游实现有误，原样转出去让宿主自己的 server 报错
            self._mode = "passthrough"
            return
        status = int(start.get("status", 200))
        headers = _headers_to_dict(start.get("headers", []))
        raw = b"".join(self._body)

        wrapped = None
        if raw and _is_json(headers):
            wrapped = self._wrap(status, raw)
        if wrapped is None:
            await self._relay(start)
            if raw:
                await self._relay(
                    {"type": "http.response.body", "body": raw, "more_body": False}
                )
            else:
                await self._relay({"type": "http.response.body", "body": b""})
            self._mode = "passthrough"
            return

        merged = {k: v for k, v in headers.items() if k != "content-length"}
        merged["content-length"] = str(len(wrapped))
        await self._relay({**start, "headers": _dict_to_headers(merged)})
        await self._relay({"type": "http.response.body", "body": wrapped, "more_body": False})
        self._mode = "passthrough"

    def _wrap(self, status: int, raw: bytes) -> bytes | None:
        """返回包装后的 body；``None`` 表示不包装（透传）。"""
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None

        trace_id = str(_state(self._scope).get(TRACE_ID_KEY, ""))
        if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
            error = payload["error"]
            body: dict[str, Any] = {
                "code": str(error.get("code") or f"http_{status}"),
                "message": str(error.get("message") or ""),
                "data": None,
            }
        elif isinstance(payload, dict) and "code" in payload and "message" in payload:
            # 已经是统一体（宿主自定义接口）：只补 trace_id，不重复包装
            body = {**payload, "trace_id": payload.get("trace_id") or trace_id}
            return json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif status >= 400:
            body = {"code": f"http_{status}", "message": str(payload), "data": None}
        else:
            body = {"code": 0, "message": "ok", "data": payload}
        body["trace_id"] = trace_id
        return json.dumps(body, ensure_ascii=False).encode("utf-8")


# --------------------------------------------------------------------- 链
class MiddlewareChain:
    """把若干层装成一个 ASGI callable。

    装配期就要报错的三件事（都拖到线上才发现的那种）：

    - 同一层装两次；
    - 认不出的层（拼错枚举名时静默跳过 = 该层根本没生效）；
    - Identity 与 RateLimit 共用同一个 ``RateLimiter``（一次请求被扣两次额度）。
    """

    __slots__ = ("_app", "_handler", "_layers")

    def __init__(self, app: CallNext, layers: Iterable[LayerMiddleware] = ()) -> None:
        self._app = app
        by_layer: dict[Layer, LayerMiddleware] = {}
        for middleware in layers:
            if not isinstance(middleware, LayerMiddleware):
                raise TypeError(
                    f"层必须是 LayerMiddleware 子类，收到 {type(middleware).__name__}"
                )
            if middleware.layer in by_layer:
                raise ValueError(f"层 {middleware.layer.value} 装了两次")
            by_layer[middleware.layer] = middleware
        self._layers = by_layer
        self._check_limiter_overlap()
        self._handler = self._build()

    # ------------------------------------------------------------- 装配期校验
    def _check_limiter_overlap(self) -> None:
        identity = self._layers.get(Layer.IDENTITY)
        rate_limit = self._layers.get(Layer.RATE_LIMIT)
        if identity is None or rate_limit is None:
            return
        identity_limiter = identity.limiter  # type: ignore[attr-defined]
        if identity_limiter is not None and identity_limiter is rate_limit.limiter:  # type: ignore[attr-defined]
            raise ValueError(
                "Identity 与 RateLimit 共用了同一个 RateLimiter：AuthGateway.authenticate "
                "内部已经扣过一次令牌，再扣一次会让额度腰斩。请二选一，或给 RateLimit "
                "换一个独立实例"
            )

    def _build(self) -> CallNext:
        handler: CallNext = self._app
        for layer in reversed(execution_order(self._layers.keys())):
            middleware = self._layers[layer]
            downstream = handler

            async def _step(
                scope: Scope,
                receive: Receive,
                send: Send,
                _mw: LayerMiddleware = middleware,
                _next: CallNext = downstream,
            ) -> None:
                await _mw.handle(scope, receive, send, _next)

            handler = _step
        return handler

    # ------------------------------------------------------------- 运行 / 观测
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # C-T3：非 http scope（lifespan / websocket）不参与链，直接给 app
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return
        # 先把 state 建好：下游不管是中间件还是业务 app，都可以直接下标取用，
        # 不必每处都写 ``scope.setdefault("state", {})``（写漏一处就是 KeyError）
        _state(scope)
        await self._handler(scope, receive, send)

    def layers(self) -> tuple[Layer, ...]:
        """已装配的层，按**逻辑序**。"""
        return tuple(layer for layer in LAYER_ORDER if layer in self._layers)

    def order(self) -> tuple[Layer, ...]:
        """实际执行顺序（``UnifiedResponse`` 在最前）。"""
        return execution_order(self._layers.keys())

    def get(self, layer: Layer) -> LayerMiddleware | None:
        return self._layers.get(layer)


# --------------------------------------------------------------------- 工厂
def build_default_chain(
    app: CallNext,
    *,
    auth: Any = None,
    public_paths: Iterable[str] = (),
    cors_origins: Sequence[str] = (),
    idempotency: bool = True,
    meter: Meter | None = None,
    quota: Quota | None = None,
    rate_limiter: RateLimiter | None = None,
    unified: bool = True,
    unified_paths: Sequence[str] | None = None,
    unified_skip: Sequence[str] = ("/healthz",),
    audit: bool = True,
) -> MiddlewareChain:
    """按需装出一条完整链。

    参数即开关：``meter`` / ``quota`` 都给才装 QuotaMeter，``rate_limiter`` 给才装
    RateLimit。**没有哪一层是「默认全开」**——链上的每一层都会改变对外行为，
    让宿主逐项显式开启比默认打开再关掉安全。
    """
    layers: list[LayerMiddleware] = [TraceContextMiddleware()]
    if cors_origins:
        layers.append(CORSMiddleware(cors_origins))
    if idempotency:
        layers.append(IdempotencyMiddleware())
    if auth is not None:
        layers.append(IdentityMiddleware(auth, public_paths=public_paths))
    layers.append(TenantContextMiddleware())
    if meter is not None and quota is not None:
        layers.append(QuotaMeterMiddleware(meter, quota))
    if rate_limiter is not None:
        layers.append(RateLimitMiddleware(rate_limiter, auth=auth))
    if audit:
        layers.append(AuditMiddleware())
    if unified:
        layers.append(
            UnifiedResponseMiddleware(paths=unified_paths, skip_paths=unified_skip)
        )
    return MiddlewareChain(app, layers)
