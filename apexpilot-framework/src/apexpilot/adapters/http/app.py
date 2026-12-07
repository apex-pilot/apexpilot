"""ASGI 应用：把 SDK 能力暴露成 HTTP。

手写 ASGI callable（零依赖），可被 uvicorn 直接跑，也可 ``app.mount("/apex", ...)``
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
from typing import Any
from urllib.parse import parse_qs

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
from ...gateway.openapi.registry import OpenAPIError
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


class ApexHttpApp:
    """ASGI 应用。构造后可直接 ``await app(scope, receive, send)``。"""

    __slots__ = (
        "_auth",
        "_error_mapper",
        "_max_body",
        "_public",
        "_router",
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

        request_id = uuid.uuid4().hex[:_REQUEST_ID_LEN]
        method = str(scope.get("method", "GET")).upper()
        path = str(scope.get("path", "/")) or "/"
        raw_query = scope.get("query_string", b"")
        query = {k: v[0] for k, v in parse_qs(raw_query.decode("latin-1")).items()}
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }

        try:
            body = await self._read_body(receive)
        except ValueError as exc:
            too_large = Response.error(413, "payload_too_large", str(exc))
            await _send(send, _with_request_id(too_large, request_id))
            return

        request = Request(
            method, path, query=query, headers=headers, body=body, app_state=self._state
        )
        # 中间件链里的 Identity 已经把身份放进 scope.state。这里接过来但不重复校验：
        # 一次请求只该验一次签（验签发两次就是双倍 CPU 与双倍限流额度）。
        principal = _principal_from_scope(scope)
        if principal is not None:
            request.set_principal(principal)

        try:
            response = await self._dispatch(request)
        except Exception as exc:  # noqa: BLE001 - 兜底必须存在，否则连接会挂住
            response = self._error_mapper(exc)
            # 只有真正的内部错误才打堆栈；认证错误是正常业务分支，打堆栈会淹掉日志
            if not isinstance(exc, AuthError):
                _log.exception("未处理的异常 request_id=%s %s %s", request_id, method, path)

        await _send(send, _with_request_id(response, request_id))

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

    async def _read_body(self, receive: Callable[..., Any]) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            if message.get("type") != "http.request":
                continue
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > self._max_body:
                raise ValueError(f"请求体超过上限 {self._max_body} 字节（已读 {total}）")
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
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
    if isinstance(exc, OpenAPIError):
        return Response.error(400, exc.code, str(exc))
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


async def _send(send: Callable[..., Any], response: Response) -> None:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in response.headers.items()
    ]
    await send(
        {"type": "http.response.start", "status": response.status, "headers": raw_headers}
    )
    if response.stream is not None:
        # 分块发送：SSE 要靠这条路。「先发头、后慢慢发数据」是一次性 body 表达不了的，
        # 而一次性发完整个 SSE 流等于关掉流式，那和直接返回 JSON 没区别。
        async for chunk in response.stream:
            await send(
                {"type": "http.response.body", "body": chunk, "more_body": True}
            )
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        return
    await send({"type": "http.response.body", "body": response.body})


def _with_request_id(response: Response, request_id: str) -> Response:
    headers = dict(response.headers)
    headers.setdefault("x-request-id", request_id)
    # stream 必须透传：丢了它会把 SSE 静默变成空响应，而状态码还是 200
    return Response(
        status=response.status,
        body=response.body,
        headers=headers,
        stream=response.stream,
    )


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
) -> Any:
    """建一个可挂载的 ASGI 应用。

    ``middleware`` 给一串中间件层就顺手套成 :class:`MiddlewareChain`（顺序由层自己
    的 ``layer`` 决定，**不按传入顺序**——传错顺序是最容易发生又最难发现的错）。
    """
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

