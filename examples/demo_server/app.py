"""demo 应用：把 auth + http + metering 装在一起。

用途只有一个：让四件套里「试验台面板真实调用（非 mock）」有东西可调。

**它不是生产样板**：``/auth/dev-token`` 端点在生产里绝不该存在——那是把
签发权直接挂在公网上。这里保留它，是为了让面板能一键拿到 token 而不必
先去某个 IDP 注册账号。
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from apexpilot.adapters.http import (
    ApexHttpApp,
    Request,
    Response,
    Router,
    create_asgi_app,
    map_error,
)
from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import BaseModelProvider, ModelChunk, Usage
from apexpilot.gateway.auth import AuthGateway, HmacTokenVerifier, RateLimit, sign_token
from apexpilot.gateway.model import (
    MemoryQuotaLedger,
    ModelGateway,
    ModelRoute,
    QuotaLimit,
    StaticQuotaPolicy,
    grant_with,
)
from apexpilot.kernel import Meter

__all__ = ("DemoBundle", "build")

#: 默认速率：突发 20 次，稳态 5 次/秒。小到能演示 429，大到不阻碍手工调试。
DEFAULT_RATE_LIMIT = RateLimit(capacity=20, refill_per_second=5.0)


@dataclass(frozen=True)
class DemoBundle:
    """装好的一整套东西。测试与面板都用它，不自己拼。"""

    app: ApexHttpApp
    gateway: AuthGateway
    meter: Meter
    models: ModelGateway
    router: Router
    secret: str


class _BadRequest(Exception):
    """demo 内部的参数错误，由 handler 自己翻译成 400。"""


class _EchoProvider(BaseModelProvider):
    """假供应商：回显用户最后一句，并报一份固定 usage。

    它的职责是让网关的路由/scope/配额/记账被**真实驱动**，不是模拟某个供应商
    的 HTTP 协议——真适配器由宿主实现（那才是 ``ModelProvider`` 的用途）。

    分片发送而不是一次给完，是为了让"流式聚合""取最后一片的 usage"这些路径
    在 demo 里也真的走到，而不是只在单测里走到。
    """

    def __init__(
        self,
        model_id: str,
        *,
        input_tokens: int = 12,
        output_tokens: int = 8,
        pieces: int = 3,
    ) -> None:
        self._model_id = model_id
        self._input_tokens = input_tokens
        self._output_tokens = output_tokens
        self._pieces = max(1, pieces)

    @property
    def model_id(self) -> str:
        return self._model_id

    async def _astream(self, messages, *, tools, **options) -> Any:
        prompt = messages[-1].text if messages else ""
        reply = f"[{self._model_id}] 收到：{prompt}"
        step = max(1, len(reply) // self._pieces)
        for start in range(0, len(reply), step):
            piece = reply[start : start + step]
            last = start + step >= len(reply)
            yield ModelChunk(
                delta_text=piece,
                usage=(
                    Usage(input_tokens=self._input_tokens, output_tokens=self._output_tokens)
                    if last
                    else None
                ),
                finish_reason="stop" if last else None,
            )


def build(
    *,
    secret: str | None = None,
    rate_limit: RateLimit | None = DEFAULT_RATE_LIMIT,
) -> DemoBundle:
    """装配 demo 应用。

    :param secret: 不传则**每次启动随机生成**。随机而不是写死：写死的密钥进了
        仓库就等于公开密钥，那个坏习惯就是架构 §6.3 点名的「密钥默认值」问题的来源。
        代价是重启后旧 token 失效——demo 场景正好顺便演示 401。
    """
    resolved = secret or secrets.token_urlsafe(32)
    gateway = AuthGateway(HmacTokenVerifier(resolved), rate_limit=rate_limit)
    meter = Meter(max_events=200)

    # 两档限额同时生效（窗口 + 累计），任一超限即拒——正是裁决要求的「两种口径都要」。
    models = ModelGateway(
        [
            ModelRoute("smart", _EchoProvider("demo/smart"), description="通用档，无 scope 要求"),
            # premium 要求额外 scope：默认 token 里没有，界面上改个名字就能看到 403
            ModelRoute(
                "premium",
                _EchoProvider("demo/premium", input_tokens=40, output_tokens=20),
                requires_scope="model:premium",
                description="高档，需要 model:premium",
            ),
        ],
        quota_policy=StaticQuotaPolicy(
            grant_with(
                QuotaLimit("daily", 10_000, window_seconds=86_400),
                QuotaLimit("lifetime", 100_000),
            )
        ),
        ledger=MemoryQuotaLedger(),
        meter=meter,
    )
    router = Router()

    def healthz(_request: Request) -> Response:
        return Response.json({"ok": True, "service": "apexpilot-demo"})

    def dev_token(request: Request) -> Response:
        """签发一个开发用令牌。**公开端点，所以自己限流**。"""
        _enforce_public_limit(gateway, request)
        payload = _as_object(request.json())
        scopes = payload.get("scopes", ["chat"])
        if isinstance(scopes, str):
            scopes = [scopes]
        token = sign_token(
            resolved,
            subject=str(payload.get("sub") or "demo-user"),
            tenant=(str(payload["tenant"]) if payload.get("tenant") else None),
            scopes=scopes,
            expires_in=float(payload.get("expires_in") or 3600.0),
        )
        _record(meter, request, ok=True)
        return Response.json({"access_token": token, "token_type": "Bearer"})

    def whoami(request: Request) -> Response:
        principal = request.principal
        _record(meter, request, ok=True)
        return Response.json(
            {
                "subject": principal.subject_id,
                "tenant": principal.tenant_id,
                "scopes": sorted(principal.scopes),
                "anonymous": principal.is_anonymous,
            }
        )

    def echo(request: Request) -> Response:
        """需要 ``chat`` scope。用来演示 403 与 scope 判定。"""
        gateway.require_scope(request.principal, "chat")
        payload = _as_object(request.json())
        _record(meter, request, ok=True)
        return Response.json({"received": payload})

    def usage(_request: Request) -> Response:
        totals = meter.totals()
        entries = meter.entries()
        return Response.json(
            {
                "totals": {
                    "calls": totals.calls,
                    "failures": totals.failures,
                    "tokens": totals.total_tokens,
                    "duration": round(totals.duration, 4),
                },
                "by_route": [
                    {
                        "name": entry.name,
                        "calls": entry.total.calls,
                        "failures": entry.total.failures,
                    }
                    for entry in entries
                    if entry.kind == "http"
                ],
                "dropped": meter.dropped,
            }
        )

    async def model_invoke(request: Request) -> Response:
        """非流式模型调用。走网关：路由 → scope → 配额 → provider → 记账。"""
        payload = _as_object(request.json())
        name = str(payload.get("model") or "smart")
        text = str(payload.get("message") or "").strip()
        if not text:
            raise _BadRequest("message 不能为空")
        response = await models.ainvoke(request.principal, name, [Message.user(text)])
        _record(meter, request, ok=True)
        return Response.json(
            {
                "model": name,
                "text": response.message.text,
                "finish_reason": response.finish_reason,
                "usage": _usage_dict(response.usage),
            }
        )

    async def model_stream(request: Request) -> Response:
        """逐片收集后一次性返回。

        **HTTP 层不是 SSE**：demo 的 ASGI 宿主把响应收齐再写，做不到边产边推。
        但网关的 ``astream`` 路径是真的被逐片驱动的（下面就是 ``async for``），
        所以路由/配额/中途记账这些逻辑都真实生效。真 SSE 与断线续推在事件网关
        （Q-13）一起做，那时宿主也要换。
        """
        payload = _as_object(request.json())
        name = str(payload.get("model") or "smart")
        text = str(payload.get("message") or "").strip()
        if not text:
            raise _BadRequest("message 不能为空")
        pieces: list[str] = []
        usage: Usage | None = None
        async for chunk in models.astream(request.principal, name, [Message.user(text)]):
            if chunk.delta_text:
                pieces.append(chunk.delta_text)
            if chunk.usage is not None:
                usage = chunk.usage
        _record(meter, request, ok=True)
        return Response.json(
            {
                "model": name,
                "chunks": pieces,
                "text": "".join(pieces),
                "usage": _usage_dict(usage),
                # 诚实标注：调用方若以为这是真流式，会写出"边收边渲染"的代码，
                # 然后在真实 SSE 上才发现假设不成立
                "streamed": False,
            }
        )

    def model_quota(request: Request) -> Response:
        """当前主体的各档配额用量。"""
        snapshots = models.quota_state(request.principal)
        _record(meter, request, ok=True)
        return Response.json(
            {
                "subject": request.principal.subject_id,
                "routes": [route.name for route in models.routes()],
                "limits": [
                    {
                        "name": snap.name,
                        "used": snap.used,
                        "limit": snap.limit,
                        "remaining": snap.remaining,
                        "window_seconds": snap.window_seconds,
                        "exhausted": snap.exhausted,
                    }
                    for snap in snapshots
                ],
            }
        )

    router.get("/healthz", healthz)
    router.post("/auth/dev-token", dev_token)
    router.get("/auth/whoami", whoami)
    router.post("/echo", echo)
    router.get("/usage", usage)
    router.post("/model/invoke", model_invoke)
    router.post("/model/stream", model_stream)
    router.get("/model/quota", model_quota)

    app = create_asgi_app(
        router=router,
        auth=gateway,
        # dev-token 必须匿名可达，否则面板无从拿到第一个 token
        public_paths=("/auth/dev-token",),
        state={"meter": meter, "gateway": gateway, "models": models},
        # demo 自己的参数错误映射成 400；不映射的话会落到默认的 500——
        # 「客户端传错了」和「服务端炸了」是两回事，混在一起会让排障方向完全错
        error_mapper=_map_demo_error,
    )
    return DemoBundle(
        app=app, gateway=gateway, meter=meter, models=models, router=router, secret=resolved
    )


def _enforce_public_limit(gateway: AuthGateway, request: Request) -> None:
    """公开端点绕过了认证，也就绕过了认证里的限流，得自己补一道。"""
    limiter = gateway.limiter
    if limiter is not None:
        limiter.allow(gateway.rate_key(None, ip=request.client_ip()))


def _as_object(payload: Any) -> Mapping[str, Any]:
    if payload is None:
        return {}
    if not isinstance(payload, Mapping):
        raise _BadRequest(f"请求体应为 JSON 对象，当前是 {type(payload).__name__}")
    return payload


def _usage_dict(usage: Usage | None) -> dict[str, int]:
    """供应商没给 usage 时按 0 返回，而不是省略字段——省略会让调用方各自补默认值。"""
    if usage is None:
        return {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    return {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "total_tokens": usage.total_tokens,
    }


def _record(meter: Meter, request: Request, *, ok: bool) -> None:
    """按路由记一次用量。键用 ``METHOD path``，方便面板按端点看调用量。"""
    meter.record_usage(
        "http",
        f"{request.method} {request.path}",
        calls=1,
        ok=ok,
        tenant=getattr(request.principal, "tenant_id", None) or "",
        user=getattr(request.principal, "subject_id", None) or "",
    )


def _map_demo_error(exc: BaseException) -> Response:
    if isinstance(exc, _BadRequest):
        return Response.error(400, "bad_request", str(exc))
    return map_error(exc)
