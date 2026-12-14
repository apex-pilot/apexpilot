"""ASGI 应用：把 SDK 能力暴露成 HTTP。

手写 ASGI callable（只用标准库），可被 uvicorn 直接跑，也可 ``app.mount("/apex", ...)``
挂到 FastAPI/Starlette 里。

三个不能妥协的点：

1. **未捕获异常只返回 500 + 请求 id**，不把异常细节写进响应体——那会把内部结构、
   文件路径、SQL 片段泄露给外部。完整堆栈进日志。
2. **请求体大小上限**。不加限制的话一个超大 POST 就能把内存打满。
3. **认证在路由之前**（除白名单）。否则某条路由会忘记加认证，而那类遗漏
   通常到上线后才发现。
"""

from __future__ import annotations

import inspect
import logging
import uuid
from collections.abc import Callable, Sequence
from functools import lru_cache
from typing import Any

from ...gateway.auth.errors import (
    AuthError,
    ExpiredTokenError,
    InsufficientScopeError,
    InvalidTokenError,
    MissingCredentialError,
    RateLimitedError,
)
from ...gateway.model.errors import (
    ModelRouteNotFoundError,
    ModelScopeForbiddenError,
    QuotaExceededError,
)
from ...gateway.tenant.errors import TenantError
from .middleware import PRINCIPAL_KEY, LayerMiddleware, MiddlewareChain
from .router import Router
from .types import Request, Response

__all__ = ("ApexHttpApp", "create_asgi_app", "map_error")

#: 无需认证的路径。**默认只有健康检查**：白名单每多一条，就多一处被遗忘的面。
PUBLIC_PATHS = frozenset({"/healthz"})

#: 响应体里的请求 id 长度。短到能人工报给运维，长到不会撞。
_REQUEST_ID_LEN = 8

_log = logging.getLogger("apexpilot.adapters.http")


def _require_starlette() -> None:
    """没装 starlette 时给一句能照做的报错，而不是裸的 ModuleNotFoundError。"""
    try:
        import starlette  # noqa: F401, PLC0415 - 延迟导入：无 http extra 时不该在 import 期就炸
    except ImportError as exc:  # pragma: no cover - 依赖缺失路径
        raise RuntimeError(
            "adapters.http 的协议层需要 starlette："
            'pip install "apexpilot-framework[http]"'
        ) from exc


class ApexHttpApp:
    """ASGI 应用。构造后可直接 ``await app(scope, receive, send)``。

    **ASGI 协议层交给 Starlette**（scope/receive/send 解析、body 流读取、响应发送），
    本类只保留业务契约：``Router`` 匹配、认证、错误映射、``Request``/``Response``。
    手写协议收发曾是 bug 温床（body 上限、分块响应、异常时挂住连接），这些细节
    框架已经处理得比我们稳。
    """

    __slots__ = (
        "_auth",
        "_error_mapper",
        "_max_body",
        "_public",
        "_router",
        "_starlette",
        "_state",
        "_websocket",
    )

    def __init__(
        self,
        *,
        router: Router,
        auth: Any = None,
        public_paths: Sequence[str] = (),
        max_body_bytes: int = 1_000_000,
        state: Any = None,
        error_mapper: Callable[[BaseException], Response] | None = None,
        websocket: Any = None,
    ) -> None:
        if max_body_bytes < 1:
            raise ValueError(f"max_body_bytes 至少为 1，当前为 {max_body_bytes!r}")
        self._router = router
        self._auth = auth
        self._public = frozenset(PUBLIC_PATHS) | frozenset(public_paths)
        self._max_body = max_body_bytes
        self._state = state
        self._error_mapper = error_mapper if error_mapper is not None else map_error
        #: websocket 应用（``WebSocketApp``）。不传就是旧行为：收到 ws scope 直接报错，
        #: 而不是静默挂住——「能连上但永远没响应」比明确拒绝难排查得多。
        self._websocket = websocket
        self._starlette = self._build_starlette()

    def _build_starlette(self) -> Any:
        """建一个 catch-all 的 Starlette 应用。

        只有一条路由 ``/{path:path}``：路径匹配仍由 ``Router`` 负责（它要区分 404 与
        405，还要在装配期拒绝重复路由），Starlette 只管把 ASGI 协议翻译成 Request。

        ``methods`` 必须**显式列全**：Starlette 的 ``Route(methods=None)`` 会退化成
        ``{"GET","HEAD"}``，POST 请求会被框架先拦成 405，``Router`` 就没机会返回带
        ``Allow`` 头的 405——两者的区别在于「框架猜的」和「路由表算的」，后者才对。
        """
        _require_starlette()
        from starlette.applications import Starlette
        from starlette.routing import Route as StarletteRoute

        return Starlette(
            routes=[
                StarletteRoute(
                    "/{_apex_path:path}",
                    self._handle,
                    methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                )
            ]
        )

    # ----------------------------------------------------------------- ASGI
    async def __call__(
        self, scope: dict[str, Any], receive: Callable[..., Any], send: Callable[..., Any]
    ) -> None:
        scope_type = scope.get("type")
        if scope_type == "websocket":
            if self._websocket is None:
                raise RuntimeError("只处理 http，收到 'websocket'（需要 websocket= 参数）")
            await self._websocket(scope, receive, send)
            return
        if scope_type != "http":
            raise RuntimeError(f"只处理 http，收到 {scope_type!r}")
        await self._starlette(scope, receive, send)

    async def _handle(self, request: Any) -> Any:
        """Starlette 端点：starlette Request → 自研 Request → 自研 Response → starlette。"""
        request_id = uuid.uuid4().hex[:_REQUEST_ID_LEN]
        method = str(request.method).upper()
        path = str(request.url.path) or "/"

        try:
            body = await self._read_body(request)
        except ValueError as exc:
            too_large = Response.error(413, "payload_too_large", str(exc))
            return _to_starlette(too_large, request_id)

        apex_request = Request(
            method,
            path,
            # 多值参数取第一个，与旧的 parse_qs + v[0] 行为一致
            query={k: v for k, v in request.query_params.items()},
            headers={k.lower(): v for k, v in request.headers.items()},
            body=body,
            app_state=self._state,
        )
        # 中间件链里的 Identity 已经把身份放进 scope.state。这里接过来但不重复校验：
        # 一次请求只该验一次签（验签发两次就是双倍 CPU 与双倍限流额度）。
        principal = _principal_from_scope(request.scope)
        if principal is not None:
            apex_request.set_principal(principal)

        try:
            response = await self._dispatch(apex_request)
        except Exception as exc:  # noqa: BLE001 - 兜底必须存在，否则连接会挂住
            response = self._error_mapper(exc)
            # 只有真正的内部错误才打堆栈；认证错误是正常业务分支，打堆栈会淹掉日志
            if not isinstance(exc, AuthError):
                _log.exception("未处理的异常 request_id=%s %s %s", request_id, method, path)

        return _to_starlette(response, request_id)

    async def _dispatch(self, request: Request) -> Response:
        # 1. 认证在路由之前：路由处理器不可能「忘记」加认证。
        #    principal 已被上游 Identity 中间件填好时跳过——同一次请求不验两次签。
        if (
            self._auth is not None
            and request.path not in self._public
            and request.principal is None
        ):
            principal = self._auth.authenticate(
                request.bearer_token(), ip=request.client_ip()
            )
            request.set_principal(principal)

        route, params, path_exists = self._router.match(request.method, request.path)
        if route is None:
            if path_exists:
                allow = ", ".join(self._router.allowed_methods(request.path))
                return Response.error(
                    405,
                    "method_not_allowed",
                    f"{request.path} 不支持 {request.method}（允许：{allow}）",
                    headers={"allow": allow},
                )
            return Response.error(404, "not_found", f"没有路由 {request.method} {request.path}")

        request.params = dict(params)
        result = route.handler(request)
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, Response):
            raise TypeError(
                f"处理器 {route.method} {route.path} 返回 {type(result).__name__}，必须是 Response"
            )
        return result

    async def _read_body(self, request: Any) -> bytes:
        """边读边判上限。

        不用 ``await request.body()``：那会先把整个体读进内存再检查，上限就形同虚设
        ——攻击者只要发一个 10GB 的体，限制在「读完才生效」就等于没有。
        """
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > self._max_body:
                raise ValueError(f"请求体超过上限 {self._max_body} 字节（已读 {total}）")
            chunks.append(chunk)
        return b"".join(chunks)


# --------------------------------------------------------------------- 错误映射
def map_error(exc: BaseException) -> Response:
    """把 SDK 异常翻译成 HTTP 状态码。

    映射表显式写，不做「猜属性」：状态码错了客户端会做错决策
    （拿 500 当可重试、拿 403 当该刷新 token）。
    """
    if isinstance(exc, MissingCredentialError):
        return Response.error(401, "missing_credential", str(exc))
    if isinstance(exc, ExpiredTokenError):
        return Response.error(401, "expired_token", str(exc))
    if isinstance(exc, InvalidTokenError):
        return Response.error(401, "invalid_token", str(exc))
    if isinstance(exc, InsufficientScopeError):
        return Response.error(403, "forbidden", str(exc))
    if isinstance(exc, RateLimitedError):
        return Response.error(
            429,
            "rate_limited",
            str(exc),
            headers={"retry-after": f"{exc.retry_after:.2f}"},
        )
    if isinstance(exc, TenantError):
        return Response.error(exc.status, exc.code, str(exc))
    if isinstance(exc, ModelRouteNotFoundError):
        return Response.error(404, "model_not_found", str(exc))
    if isinstance(exc, ModelScopeForbiddenError):
        return Response.error(403, "forbidden", str(exc))
    if isinstance(exc, QuotaExceededError):
        # 累计口径的 retry_after 是 None：永远不恢复，给个 Retry-After 只会诱导
        # 调用方无意义地重试
        headers = (
            {"retry-after": f"{exc.retry_after:.2f}"} if exc.retry_after is not None else {}
        )
        return Response.error(429, "quota_exceeded", str(exc), headers=headers)
    return Response.error(500, "internal_error", "内部错误")


def _to_starlette(response: Response, request_id: str) -> Any:
    """自研 ``Response`` → Starlette 响应，并补上 ``x-request-id``。"""
    from starlette.responses import Response as StarletteResponse

    headers = dict(response.headers)
    headers.setdefault("x-request-id", request_id)
    if response.stream is not None:
        # 分块发送：SSE 要靠这条路。「先发头、后慢慢发数据」是一次性 body 表达不了的，
        # 而一次性发完整个 SSE 流等于关掉流式，那和直接返回 JSON 没区别。
        return _stream_response_class()(response.stream, response.status, headers)
    return StarletteResponse(
        content=response.body, status_code=response.status, headers=headers
    )


@lru_cache(maxsize=1)
def _stream_response_class() -> type:
    """Starlette 的 ``Response`` 子类，但**不**起 anyio TaskGroup。

    为什么不用 ``StreamingResponse``：它为了在客户端断开时能及时收尾，会起一个
    TaskGroup 里的子任务常驻 ``await receive()``。一旦外层被取消（``asyncio.wait_for``、
    中间件超时、测试驱动），TaskGroup 会等那个子任务退出，而它正卡在 receive 上——
    整个事件循环跟着挂住。SSE 是**无限流**，取消是常态而不是异常路径，这条必须可预测。

    代价是客户端断开时我们要等下一次 ``send`` 才会察觉（真实服务器会抛
    ``ClientDisconnect``）。对 SSE 足够：没有客户端会一边断开一边还期待收数据。
    """
    from starlette.responses import Response as StarletteResponse

    class _StreamResponse(StarletteResponse):  # type: ignore[misc]
        media_type = None

        def __init__(self, stream: Any, status: int, headers: dict[str, str]) -> None:
            super().__init__(status_code=status, headers=headers)
            self._apex_stream = stream

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            await send(
                {
                    "type": "http.response.start",
                    "status": self.status_code,
                    "headers": self.raw_headers,
                }
            )
            async for chunk in self._apex_stream:
                await send(
                    {"type": "http.response.body", "body": chunk, "more_body": True}
                )
            await send({"type": "http.response.body", "body": b"", "more_body": False})

    return _StreamResponse


def _principal_from_scope(scope: dict[str, Any]) -> Any:
    """从 ASGI scope 里取中间件放好的身份。"""
    state = scope.get("state")
    if isinstance(state, dict):
        return state.get(PRINCIPAL_KEY)
    return None


# --------------------------------------------------------------------- 工厂
def create_asgi_app(
    *,
    router: Router,
    auth: Any = None,
    public_paths: Sequence[str] = (),
    max_body_bytes: int = 1_000_000,
    state: Any = None,
    error_mapper: Callable[[BaseException], Response] | None = None,
    middleware: Sequence[LayerMiddleware] | None = None,
    websocket: Any = None,
    tool_admin: Any = True,
    tool_admin_public: bool = False,
) -> Any:
    """建一个可挂载的 ASGI 应用。

    ``middleware`` 给一串中间件层就顺手套成 :class:`MiddlewareChain`（顺序由层自己
    的 ``layer`` 决定，**不按传入顺序**——传错顺序是最容易发生又最难发现的错）。

    ``tool_admin``：要不要把 ToolBridge 声明管理页（``/_tools``）一起挂上。
    **默认挂只读面板**，用内存仓库（零 IO、重启即空）——这样「起服务就能看见页面」
    不必写任何一行装配代码。

    - ``True``（默认）：挂只读面板，面板数据是空的，等使用者往 store 里填；
    - 传一个 ``ToolSpecStore`` 实例：挂面板并用它当仓库（例如
      ``JsonFileToolSpecStore("~/.apexpilot/tool_specs.json")`` 可跨重启保留）；
    - ``False``：完全不挂，路由表里不会有 ``/_tools``。

    ``tool_admin_public``：要不要把面板路径放进认证白名单。默认 ``False`` ——
    没配 ``auth`` 时面板本来就可见；配了 ``auth`` 说明在意「谁能看」，
    而面板会暴露「这个服务挂了哪些 HTTP 工具」，不该默认公开。
    """
    if tool_admin is not False and tool_admin is not None:
        # 延迟导入：adapters 是底层，不该在 import 期反向依赖 gateway
        from ...gateway.tool_bridge import (
            MemoryToolSpecStore,
            install_tool_admin,
            tool_admin_paths,
        )

        store = MemoryToolSpecStore() if tool_admin is True else tool_admin
        install_tool_admin(router, store=store, allow_write=False)
        if tool_admin_public:
            public_paths = (*public_paths, *tool_admin_paths())

    app = ApexHttpApp(
        router=router,
        auth=auth,
        public_paths=public_paths,
        max_body_bytes=max_body_bytes,
        state=state,
        error_mapper=error_mapper,
        # WS 单独一个 ASGI app：两条协议的认证方式不同（浏览器 WS 不能带头），
        # 硬塞进同一条中间件链只会让两边都变形
        websocket=websocket,
    )
    if middleware:
        return MiddlewareChain(app, middleware)
    return app

