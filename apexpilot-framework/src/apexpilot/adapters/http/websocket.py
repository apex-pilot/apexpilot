"""WebSocket 接入：ASGI 通道、帧编解码、按路径分发。

为什么自己做而不是引 ``websockets`` / ``starlette``：内核的硬约束是核心依赖为空。
WebSocket 在服务端只有两件事要做——**认 ASGI 消息**（握手由宿主服务器完成）
和**编解码帧**（宿主自己写裸 socket 时才用得上）。两件事各一百来行，
引入一个框架等于为了这两件事把整个 ASGI 栈也拖进来。

三个判断点：

1. **不自动接受连接**。握手要不要接受由 handler 决定——先校验凭证再 accept，
   才能在握手阶段就拒掉非法客户端，而不是接受之后再发一条 close（对客户端来说
   那叫「连上了又被踢」，无法区分「认证失败」与「服务故障」）。
2. **消息上限必须有**。WebSocket 是长连接，一个不限长的帧可以把进程内存吃光；
   超限按 1009（message too big）关闭，而不是截断——截断后客户端拿到的是坏数据。
3. **handler 抛异常一律 1011**。把内部异常文本发给对端等于免费泄露实现细节；
   日志里留全量，线上只给通用码。

``ApexHttpApp`` 不处理 websocket scope（它会明确报错）。要同时提供两种协议，
把 :class:`WebSocketApp` 传给 ``ApexHttpApp(websocket=...)``，由它按 scope 类型分流。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Any

from ...gateway.auth.errors import AuthError
from ...kernel.errors import ApexPilotError

__all__ = (
    "CLOSE_INTERNAL_ERROR",
    "CLOSE_MESSAGE_TOO_BIG",
    "CLOSE_NORMAL",
    "CLOSE_POLICY_VIOLATION",
    "WebSocket",
    "WebSocketApp",
    "WebSocketAuth",
    "WebSocketDisconnected",
    "WebSocketError",
    "WebSocketRouter",
)

CLOSE_NORMAL = 1000
CLOSE_GOING_AWAY = 1001
CLOSE_POLICY_VIOLATION = 1008
CLOSE_MESSAGE_TOO_BIG = 1009
CLOSE_INTERNAL_ERROR = 1011

_PARAM = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

_log = logging.getLogger("apexpilot.adapters.http.websocket")


class WebSocketError(ApexPilotError):
    """WebSocket 层错误基类。"""


class WebSocketDisconnected(WebSocketError):
    """对端已断开。**不是故障**：长连接里这是最常见的正常终止方式。

    单独一类，是为了让 handler 能 ``except WebSocketDisconnected`` 安静退出，
    而不是把「客户端关了页面」当异常上报。
    """


# ---------------------------------------------------------------- 连接
Send = Callable[[dict[str, Any]], Awaitable[None]]
Receive = Callable[[], Awaitable[dict[str, Any]]]


class WebSocket:
    """一条连接。围绕 ASGI 消息做封装，不自己管 socket。

    handler 拿到的就是这个对象：``await ws.accept()`` → ``async for text in ws``
    → ``await ws.close()``。
    """

    __slots__ = (
        "_headers",
        "_max_message_bytes",
        "_path",
        "_query",
        "_receive",
        "_send",
        "_state",
        "params",
        "principal",
    )

    def __init__(
        self,
        send: Send,
        receive: Receive,
        *,
        path: str = "/",
        query: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
        principal: Any = None,
        max_message_bytes: int = 1_000_000,
    ) -> None:
        if max_message_bytes < 1:
            raise ValueError(f"max_message_bytes 至少为 1，当前为 {max_message_bytes!r}")
        self._send = send
        self._receive = receive
        self._path = path
        self._query = dict(query or {})
        self._headers = {k.lower(): v for k, v in (headers or {}).items()}
        self._max_message_bytes = max_message_bytes
        self._state = "connecting"
        self.params: Mapping[str, str] = dict(params or {})
        self.principal = principal

    # ------------------------------------------------------------------ 属性
    @property
    def path(self) -> str:
        return self._path

    @property
    def query(self) -> Mapping[str, str]:
        return dict(self._query)

    @property
    def headers(self) -> Mapping[str, str]:
        return dict(self._headers)

    @property
    def accepted(self) -> bool:
        return self._state in {"accepted", "closed"}

    @property
    def closed(self) -> bool:
        return self._state == "closed"

    def header(self, name: str) -> str | None:
        return self._headers.get(name.lower())

    # ------------------------------------------------------------------ 生命周期
    async def accept(self, *, subprotocol: str | None = None) -> None:
        """接受握手。**不调用它就直接 send，符合规范的服务器会断开连接。**"""
        if self._state == "accepted":
            raise WebSocketError("连接已经接受过，不能重复 accept")
        if self._state == "closed":
            raise WebSocketDisconnected("连接已关闭，无法 accept")
        message: dict[str, Any] = {"type": "websocket.accept"}
        if subprotocol:
            message["subprotocol"] = subprotocol
        await self._send(message)
        self._state = "accepted"

    async def close(self, code: int = CLOSE_NORMAL, reason: str = "") -> None:
        """关闭连接。重复关闭是幂等的——handler 与兜底路径都可能调它。"""
        if self._state == "closed":
            return
        self._state = "closed"
        await self._send({"type": "websocket.close", "code": code, "reason": reason})

    async def reject(self, code: int = CLOSE_POLICY_VIOLATION, reason: str = "") -> None:
        """未 accept 就拒绝（``websocket.close`` 在 connecting 阶段即表示拒绝握手）。"""
        await self.close(code, reason)

    # ------------------------------------------------------------------ 收
    async def receive(self) -> tuple[str, bytes]:
        """收一条消息。返回 ``("text", bytes)`` / ``("bytes", bytes)``。

        只认 ASGI 的 ``websocket.receive`` / ``websocket.disconnect``：
        在 ASGI 下 **ping/pong 与 close 帧由服务器处理**，不会作为
        ``websocket.receive`` 交上来。

        早先这里尝试「看首字节判断控制帧」是错的：ASGI 的 bytes 消息是**数据**，
        一个以 ``0x08`` 开头的合法二进制载荷会被误判成 close 帧——连接莫名断开，
        且没有任何日志能解释。帧边界只在服务器的解帧层是真实的，这里拿到的已经是消息。
        """
        while True:
            message = await self._receive()
            kind = message.get("type")

            if kind == "websocket.disconnect":
                self._state = "closed"
                raise WebSocketDisconnected(
                    f"对端断开（code={message.get('code', CLOSE_NORMAL)}）"
                )

            if kind != "websocket.receive":
                # 未知消息类型不该让连接静默空转：继续循环会一直等到超时
                raise WebSocketError(f"无法识别的 ASGI 消息类型 {kind!r}")

            text = message.get("text")
            data = message.get("bytes")
            if text is not None:
                payload = str(text).encode("utf-8")
            elif data is not None:
                payload = bytes(data)
            else:
                continue

            if len(payload) > self._max_message_bytes:
                await self.close(CLOSE_MESSAGE_TOO_BIG, "message too big")
                raise WebSocketError(
                    f"消息超过上限 {self._max_message_bytes} 字节，"
                    f"已按 {CLOSE_MESSAGE_TOO_BIG} 关闭"
                )
            return ("text" if text is not None else "bytes", payload)

    async def receive_text(self) -> str:
        kind, payload = await self.receive()
        if kind != "text":
            raise WebSocketError("收到二进制消息，而这里期望文本")
        return payload.decode("utf-8")

    async def receive_json(self) -> Any:
        return json.loads(await self.receive_text())

    def __aiter__(self) -> AsyncIterator[str]:
        """``async for text in ws`` —— 只吐文本帧，断开时自然结束。

        这是绝大多数用法：客户端发一条、服务端回一条。让调用方自己写
        ``while True: try: ... except WebSocketDisconnected`` 只会让每处都写错一次。
        """
        return self._iter_text()

    async def _iter_text(self) -> AsyncIterator[str]:
        while True:
            try:
                kind, payload = await self.receive()
            except WebSocketDisconnected:
                return
            if kind != "text":
                continue
            yield payload.decode("utf-8")

    # ------------------------------------------------------------------ 发
    async def send_text(self, data: str) -> None:
        await self._send({"type": "websocket.send", "text": data})

    async def send_bytes(self, data: bytes) -> None:
        await self._send({"type": "websocket.send", "bytes": data})

    async def send_json(self, payload: Any) -> None:
        await self.send_text(json.dumps(payload, ensure_ascii=False))


# ---------------------------------------------------------------- 路由
WsHandler = Callable[[WebSocket], Awaitable[None]]


class WebSocketRouter:
    """路径 → handler。规则与 ``Router`` 一致（``{id}`` 占位），但独立一份。

    不复用 HTTP 的 ``Router``：它的 handler 签名是 ``(Request) -> Response``，
    硬塞进来会让两边都读不懂。唯一共享的是路径参数语法——这一点必须一致，
    否则同一个 URL 在两条协议下命中的路径不同。
    """

    __slots__ = ("_routes",)

    def __init__(self) -> None:
        self._routes: list[tuple[str, re.Pattern[str], WsHandler]] = []

    def add(self, path: str, handler: WsHandler) -> None:
        if not path.startswith("/"):
            raise ValueError(f"path 必须以 / 开头，当前为 {path!r}")
        if not callable(handler):
            raise TypeError(f"handler 必须可调用，当前为 {type(handler).__name__}")
        for existing, _, _ in self._routes:
            if existing == path:
                raise ValueError(f"WebSocket 路由 {path} 已注册，不能重复")
        pieces = []
        cursor = 0
        for match in _PARAM.finditer(path):
            pieces.append(re.escape(path[cursor : match.start()]))
            pieces.append(f"(?P<{match.group(1)}>[^/]+)")
            cursor = match.end()
        pieces.append(re.escape(path[cursor:]))
        self._routes.append((path, re.compile("^" + "".join(pieces) + "$"), handler))

    def get(self, path: str, handler: WsHandler) -> None:
        self.add(path, handler)

    def match(self, path: str) -> tuple[WsHandler, dict[str, str]] | None:
        for _, pattern, handler in self._routes:
            found = pattern.match(path)
            if found:
                return handler, dict(found.groupdict())
        return None

    @property
    def routes(self) -> tuple[str, ...]:
        return tuple(path for path, _, _ in self._routes)


class WebSocketApp:
    """ASGI 应用：按路径分发 websocket 连接。"""

    __slots__ = ("_max_message_bytes", "_router")

    def __init__(
        self, router: WebSocketRouter | None = None, *, max_message_bytes: int = 1_000_000
    ) -> None:
        self._router = router if router is not None else WebSocketRouter()
        self._max_message_bytes = max_message_bytes

    @property
    def router(self) -> WebSocketRouter:
        return self._router

    async def __call__(
        self, scope: dict[str, Any], receive: Receive, send: Send
    ) -> None:
        if scope.get("type") != "websocket":
            raise RuntimeError(f"只处理 websocket，收到 {scope.get('type')!r}")

        path = str(scope.get("path", "/")) or "/"
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        query = _parse_query(scope.get("query_string", b""))
        matched = self._router.match(path)
        if matched is None:
            # 404 语义：先收下再立刻关闭，否则部分服务器会直接断 TCP，
            # 客户端只能看到「连接重置」，不知道自己走错了路径。
            socket = WebSocket(send, receive, path=path)
            await socket.accept()
            await socket.close(CLOSE_POLICY_VIOLATION, "no route")
            return

        handler, params = matched
        socket = WebSocket(
            send,
            receive,
            path=path,
            query=query,
            headers=headers,
            params=params,
            principal=scope.get("state", {}).get("apexpilot.principal"),
            max_message_bytes=self._max_message_bytes,
        )
        try:
            await handler(socket)
        except WebSocketDisconnected:
            return
        except asyncio.CancelledError:
            # 服务端停机时的正常取消：让它继续向上传播，别吞掉
            raise
        except Exception:  # noqa: BLE001 - 兜底必须存在，否则连接会挂住
            _log.exception("WebSocket handler 异常 path=%s", path)
            await socket.close(CLOSE_INTERNAL_ERROR, "internal error")
        else:
            # handler 正常返回但没关连接：替它关，避免连接悬挂到超时
            await socket.close(CLOSE_NORMAL)


class WebSocketAuth:
    """给 WS 连接补上身份，把它包在 :class:`WebSocketApp` 外面。

    **为什么必须有这一层**：浏览器的 ``new WebSocket(url)`` 不能设置
    ``Authorization`` 头，所以 WS 的凭证只能走 query（``?token=``）或子协议。
    不封装的话，每个宿主都要把同一段「取 token → 验签 → 塞进 scope.state」重写一遍，
    而写漏的后果是 principal 为 None——表现成「连上了但立刻被 1008 踢掉」。

    三条口径与 HTTP 侧对齐：

    1. 验签失败**在握手阶段**拒绝（``websocket.close`` 1008），不是 accept 之后再关；
    2. 身份写进 ``scope["state"]["apexpilot.principal"]``，与中间件链同一位置；
    3. 限流按主体计——认证走的是同一个 :class:`AuthGateway`，不另开一条路。
    """

    __slots__ = ("_app", "_auth", "_query_param")

    def __init__(self, app: Any, auth: Any, *, query_param: str = "token") -> None:
        if not callable(app):
            raise TypeError("app 必须是 ASGI callable")
        if auth is None or not callable(getattr(auth, "authenticate", None)):
            raise TypeError("auth 必须实现 authenticate(token, ip=...)")
        self._app = app
        self._auth = auth
        self._query_param = query_param

    def _token(self, scope: Mapping[str, Any]) -> str | None:
        query = _parse_query(scope.get("query_string", b"") or b"")
        token = query.get(self._query_param)
        if token:
            return token
        for name, value in scope.get("headers", []):
            if name.decode("latin-1").lower() == "authorization":
                raw = value.decode("latin-1").strip()
                if raw.lower().startswith("bearer "):
                    return raw[7:].strip()
        return None

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "websocket":
            await self._app(scope, receive, send)
            return
        try:
            principal = self._auth.authenticate(self._token(scope))
        except AuthError as exc:
            socket = WebSocket(send, receive, path=str(scope.get("path", "/")))
            # 未 accept 就 close = 拒绝握手：客户端能明确区分「认证失败」与「服务故障」
            await socket.reject(CLOSE_POLICY_VIOLATION, f"{exc.code}: {exc}")
            return
        state = scope.get("state")
        if not isinstance(state, dict):  # 有些宿主不给 state，自己补一个
            state = {}
            scope["state"] = state
        state["apexpilot.principal"] = principal
        await self._app(scope, receive, send)


def _parse_query(raw: bytes) -> dict[str, str]:
    from urllib.parse import parse_qs

    if not raw:
        return {}
    return {key: value[0] for key, value in parse_qs(raw.decode("latin-1")).items()}
