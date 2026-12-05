"""两种 HTTP 传输。

- **Streamable HTTP**（2025-03-26+，推荐）：单端点，POST 单条消息，同步回包。
- **HTTP+SSE**（2024-11-05，deprecated 但生态里还很多）：``GET /sse`` 建流、
  ``POST /messages`` 发消息，响应从流里下发。

两者共用同一个 :class:`MCPServer`，差别只在「响应怎么回到客户端」。

**最本质的差别**：旧的靠 ``sessionId`` 把「这条 POST 的响应」路由回「那条
SSE 流」——流和请求之间没有别的关系可用；新的靠同一个 HTTP 连接，请求和响应
天然成对，所以不需要 session。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any, AsyncIterator, Mapping
from urllib.parse import urlsplit

from apexpilot.adapters.http import Request, Response, Router

from ..jsonrpc import (
    ERROR_PARSE,
    JsonRpcError,
    error_response,
    is_notification,
    parse_message,
)
from .server import PROTOCOL_VERSIONS, MCPServer

__all__ = ("mount_sse", "mount_streamable")

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})
_KEEPALIVE_SECONDS = 15.0


# ---------------------------------------------------------------- 公共小工具


def _origin_ok(request: Request, allowed: frozenset[str]) -> bool:
    """Origin 校验（规范 MUST）。

    没有这道检查，任意网页都能通过浏览器打到本地 MCP 服务——DNS rebinding 的
    标准攻击面。非浏览器客户端不带 ``Origin``，那种请求放行（它们本来就不受
    同源策略约束，拦它也没有意义）。
    """
    origin = request.headers.get("origin")
    if origin is None:
        return True
    if origin in allowed:
        return True
    parts = urlsplit(origin)
    return (parts.hostname or "").lower() in _LOCAL_HOSTS


def _json(payload: Mapping[str, Any], *, status: int = 200) -> Response:
    return Response.json(dict(payload), status=status)


def _rpc_error_payload(exc: JsonRpcError) -> dict[str, Any]:
    return error_response(None, exc.code, exc.message, exc.data)


def _protocol_version_ok(request: Request) -> Response | None:
    """``MCP-Protocol-Version`` 头校验：带了就必须认识，不带按 2025-03-26 假定。"""
    declared = request.headers.get("mcp-protocol-version")
    if declared is not None and declared not in PROTOCOL_VERSIONS:
        return Response.error(
            400,
            "unsupported_protocol_version",
            f"不支持的 MCP-Protocol-Version：{declared}（支持：{', '.join(PROTOCOL_VERSIONS)}）",
        )
    return None


def _sse_event(event: str, data: str) -> bytes:
    """一条 SSE 事件。``data`` 不能含裸换行——JSON 序列化后天然满足。"""
    return f"event: {event}\ndata: {data}\n\n".encode("utf-8")


# ------------------------------------------------------- Streamable HTTP 传输


def mount_streamable(
    router: Router,
    server: MCPServer,
    *,
    path: str = "/mcp",
    allowed_origins: frozenset[str] = frozenset(),
) -> None:
    """挂载 Streamable HTTP 端点（POST 收消息，GET 明确不支持）。"""

    async def handle_post(request: Request) -> Response:
        if not _origin_ok(request, allowed_origins):
            return Response.error(403, "forbidden_origin", "Origin 不被允许")

        # Accept 必须同时列出两种：客户端得准备好接收任意一种（规范要求）
        accept = request.headers.get("accept", "")
        if "application/json" not in accept or "text/event-stream" not in accept:
            return Response.error(
                406,
                "not_acceptable",
                "Accept 必须同时包含 application/json 与 text/event-stream",
            )

        version_problem = _protocol_version_ok(request)
        if version_problem is not None:
            return version_problem

        try:
            message = parse_message(request.body)
        except JsonRpcError as exc:
            # JSON 语法错按 HTTP 400 回（传输层就失败了）；其余信封问题回 200 +
            # JSON-RPC error——传输成功、协议不认，这两个层次不该混
            status = 400 if exc.code == ERROR_PARSE else 200
            return _json(_rpc_error_payload(exc), status=status)

        if is_notification(message):
            await server.handle(message, principal=_principal(request))
            return Response.empty(202)

        try:
            payload = await server.handle(message, principal=_principal(request))
        except JsonRpcError as exc:
            return _json(_rpc_error_payload(exc))
        if payload is None:
            return Response.empty(202)
        return _json(payload)

    async def handle_get(request: Request) -> Response:
        """不提供服务端主动消息，因此回 405。

        规范允许这么表示「本服务端不支持该能力」。开一条永不下发数据的流更糟：
        客户端会以为连上了、一直等。
        """
        return Response.error(
            405,
            "method_not_allowed",
            "本服务端不提供服务端主动消息流；请用 POST 发送请求",
            headers={"allow": "POST"},
        )

    router.post(path, handle_post)
    router.get(path, handle_get)


def _principal(request: Request) -> Any:
    """取请求身份；未认证时为 ``None``（由 MCPServer 按匿名处理）。"""
    return getattr(request, "principal", None)


# ------------------------------------------------------------ HTTP+SSE 传输


class _SseSession:
    """一条 SSE 流。POST 把响应放进队列，流从队列取出来写。"""

    __slots__ = ("closed", "queue", "session_id")

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.closed = False


def mount_sse(
    router: Router,
    server: MCPServer,
    *,
    sse_path: str = "/sse",
    message_path: str = "/messages",
    allowed_origins: frozenset[str] = frozenset(),
) -> None:
    """挂载旧版 HTTP+SSE 端点。

    会话表放在闭包里而不是模块级：模块级字典会让两个 app 实例共享会话——
    那正是「多实例隔离」要禁止的事。
    """
    sessions: dict[str, _SseSession] = {}

    async def handle_sse(request: Request) -> Response:
        if not _origin_ok(request, allowed_origins):
            return Response.error(403, "forbidden_origin", "Origin 不被允许")

        session = _SseSession(uuid.uuid4().hex)
        sessions[session.session_id] = session

        async def stream() -> AsyncIterator[bytes]:
            try:
                # 规范要求：第一个 event 必须是 endpoint，给出 POST 的 URI
                yield _sse_event(
                    "endpoint", f"{message_path}?sessionId={session.session_id}"
                )
                while not session.closed:
                    try:
                        payload = await asyncio.wait_for(
                            session.queue.get(), timeout=_KEEPALIVE_SECONDS
                        )
                    except asyncio.TimeoutError:
                        # 注释行保活：空闲太久会被代理/客户端掐断，而断了之后
                        # POST 的响应就再也送不回来了
                        yield b": keepalive\n\n"
                        continue
                    yield _sse_event(
                        "message", json.dumps(payload, ensure_ascii=False)
                    )
            finally:
                session.closed = True
                sessions.pop(session.session_id, None)

        return Response.stream_response(
            stream(),
            headers={
                "content-type": "text/event-stream; charset=utf-8",
                "cache-control": "no-cache",
                "connection": "keep-alive",
            },
        )

    async def handle_message(request: Request) -> Response:
        if not _origin_ok(request, allowed_origins):
            return Response.error(403, "forbidden_origin", "Origin 不被允许")

        session_id = request.query.get("sessionId") or ""
        session = sessions.get(session_id)
        if session is None:
            return Response.error(
                404,
                "unknown_session",
                f"没有会话 {session_id!r}：先 GET {sse_path} 建流再发消息",
            )

        try:
            message = parse_message(request.body)
        except JsonRpcError as exc:
            status = 400 if exc.code == ERROR_PARSE else 200
            return _json(_rpc_error_payload(exc), status=status)

        if is_notification(message):
            await server.handle(message, principal=_principal(request))
            return Response.empty(202)

        try:
            payload = await server.handle(message, principal=_principal(request))
        except JsonRpcError as exc:
            payload = _rpc_error_payload(exc)
        if payload is not None:
            # 响应不走 HTTP body，而是塞进队列由 SSE 流下发——这是旧版传输的
            # 核心语义：POST 只是「投递」，回包从流里来
            session.queue.put_nowait(payload)
        return Response.empty(202)

    router.get(sse_path, handle_sse)
    router.post(message_path, handle_message)
