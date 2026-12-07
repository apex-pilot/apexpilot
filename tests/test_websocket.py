"""WebSocket 接入：握手、帧编解码、连接语义与路径分发。

守的是协议边界上四件容易「看起来能跑」的事：

1. **握手串必须逐字节正确**——算错不报错，只是所有浏览器都连不上；
2. **分片与粘包按缓冲区解**——「一次读刚好一帧」在真实网络上不成立；
3. **ping 必须自动回 pong**——把它丢给业务处理，总会有人忘，
   忘了的表现是「空闲几分钟后连接莫名断开」；
4. **handler 异常只回 1011**——把内部异常文本发给对端等于免费泄露实现细节。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from apexpilot.adapters.http import (
    CLOSE_INTERNAL_ERROR,
    CLOSE_MESSAGE_TOO_BIG,
    CLOSE_NORMAL,
    CLOSE_POLICY_VIOLATION,
    ApexHttpApp,
    FrameReader,
    Router,
    WebSocket,
    WebSocketApp,
    WebSocketError,
    WebSocketRouter,
    accept_key,
    decode_frame,
    encode_frame,
)


class Channel:
    """假的 ASGI 通道：收是队列，发是记录。"""

    def __init__(self, incoming: list[dict[str, Any]] | None = None) -> None:
        self.incoming = list(incoming or [])
        self.sent: list[dict[str, Any]] = []

    async def receive(self) -> dict[str, Any]:
        if not self.incoming:
            return {"type": "websocket.disconnect", "code": 1000}
        return self.incoming.pop(0)

    async def send(self, message: dict[str, Any]) -> None:
        self.sent.append(message)

    @property
    def kinds(self) -> list[str]:
        return [message["type"] for message in self.sent]

    @property
    def texts(self) -> list[str]:
        return [m["text"] for m in self.sent if m["type"] == "websocket.send" and "text" in m]

    @property
    def close_code(self) -> int:
        for message in reversed(self.sent):
            if message["type"] == "websocket.close":
                return int(message.get("code", 0))
        return -1


def _socket(channel: Channel, **kwargs: Any) -> WebSocket:
    return WebSocket(channel.send, channel.receive, **kwargs)


# ---------------------------------------------------------------- 握手与帧
def test_accept_key_matches_rfc_example() -> None:
    """RFC 6455 §1.3 的样例。这个值错了，所有浏览器握手都会失败。"""
    assert accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


def test_accept_key_rejects_empty() -> None:
    with pytest.raises(WebSocketError):
        accept_key("   ")


@pytest.mark.parametrize("size", [0, 5, 125, 126, 65535, 65536, 70000])
def test_frame_roundtrip_across_length_encodings(size: int) -> None:
    """三档长度编码（<126 / 16 位 / 64 位）都要能原样回来。"""
    payload = b"x" * size
    encoded = encode_frame(0x2, payload)
    decoded = decode_frame(encoded)
    assert decoded is not None
    frame, rest = decoded
    assert frame.payload == payload
    assert rest == b""


def test_masked_client_frame_is_unmasked_on_decode() -> None:
    frame, rest = decode_frame(encode_frame(0x1, b"hello", mask=True))  # type: ignore[misc]
    assert frame.payload == b"hello"
    assert rest == b""


def test_partial_buffer_returns_none_instead_of_garbage() -> None:
    encoded = encode_frame(0x1, b"payload")
    for cut in range(len(encoded)):
        assert decode_frame(encoded[:cut]) is None
    assert decode_frame(encoded) is not None


def test_two_frames_in_one_buffer_leave_the_rest() -> None:
    """粘包：一次读进来两帧时，第二帧必须留在剩余缓冲区里。"""
    buffer = encode_frame(0x1, b"one") + encode_frame(0x1, b"two")
    first, rest = decode_frame(buffer)  # type: ignore[misc]
    assert first.payload == b"one"
    second, rest = decode_frame(rest)  # type: ignore[misc]
    assert second.payload == b"two"
    assert rest == b""


def test_oversized_control_frame_is_rejected_at_encode() -> None:
    with pytest.raises(WebSocketError, match="125"):
        encode_frame(0x9, b"x" * 126)


# ---------------------------------------------------------------- 连接语义
def test_accept_then_send_writes_asgi_messages() -> None:
    channel = Channel()
    socket = _socket(channel)

    async def scenario() -> None:
        await socket.accept()
        await socket.send_text("hi")
        await socket.send_json({"a": 1})
        await socket.close()

    asyncio.run(scenario())
    assert channel.kinds == [
        "websocket.accept",
        "websocket.send",
        "websocket.send",
        "websocket.close",
    ]
    assert channel.texts == ["hi", json.dumps({"a": 1}, ensure_ascii=False)]
    assert channel.close_code == CLOSE_NORMAL


def test_accept_cannot_happen_twice() -> None:
    channel = Channel()
    socket = _socket(channel)
    asyncio.run(socket.accept())
    with pytest.raises(WebSocketError, match="重复"):
        asyncio.run(socket.accept())


def test_close_is_idempotent() -> None:
    """handler 与兜底路径都可能调 close，重复调用不该抛。"""
    channel = Channel()
    socket = _socket(channel)

    async def scenario() -> None:
        await socket.accept()
        await socket.close()
        await socket.close()

    asyncio.run(scenario())
    assert channel.kinds.count("websocket.close") == 1


def test_receive_returns_text_and_bytes() -> None:
    channel = Channel(
        [
            {"type": "websocket.receive", "text": "问"},
            {"type": "websocket.receive", "bytes": b"\x00\x01"},
        ]
    )
    socket = _socket(channel)
    assert asyncio.run(socket.receive()) == ("text", "问".encode())
    assert asyncio.run(socket.receive()) == ("bytes", b"\x00\x01")


def test_frame_reader_answers_ping_and_assembles_fragments() -> None:
    """裸 socket 场景：ping 在帧层自动应答，分片要拼成一条完整消息。"""
    stream = (
        encode_frame(0x1, "前半".encode(), fin=False)
        + encode_frame(0x0, "后半".encode())
        + encode_frame(0x9, b"beat")
        + encode_frame(0x1, b"done")
    )
    written: list[bytes] = []
    chunks = [stream[:3], stream[3:9], stream[9:]]  # 故意切在帧中间与帧边界上

    async def read() -> bytes:
        return chunks.pop(0) if chunks else b""

    async def write(data: bytes) -> None:
        written.append(data)

    reader = FrameReader(read, write)
    socket = WebSocket(lambda message: asyncio.sleep(0), reader.receive)

    assert asyncio.run(socket.receive()) == ("text", "前半后半".encode())
    assert asyncio.run(socket.receive()) == ("text", b"done")
    # ping 的回复必须是一整帧 pong，而不是「一个以 0x0A 开头的二进制数据」
    decoded = decode_frame(written[0])
    assert decoded is not None and decoded[0].opcode == 0xA


def test_frame_reader_treats_binary_payload_starting_with_0x08_as_data() -> None:
    """回归：ASGI 的 bytes 是数据，不能因为首字节像控制帧就当 close 处理。"""
    channel = Channel([{"type": "websocket.receive", "bytes": b"\x08payload"}])
    assert asyncio.run(_socket(channel).receive()) == ("bytes", b"\x08payload")


def test_disconnect_is_a_normal_end_for_iteration() -> None:
    channel = Channel(
        [
            {"type": "websocket.receive", "text": "a"},
            {"type": "websocket.receive", "text": "b"},
        ]
    )
    socket = _socket(channel)

    async def collect() -> list[str]:
        return [text async for text in socket]

    assert asyncio.run(collect()) == ["a", "b"]


def test_oversized_message_closes_with_1009() -> None:
    channel = Channel([{"type": "websocket.receive", "text": "x" * 50}])
    socket = _socket(channel, max_message_bytes=10)
    with pytest.raises(WebSocketError, match="上限"):
        asyncio.run(socket.receive())
    assert channel.close_code == CLOSE_MESSAGE_TOO_BIG


def test_receive_text_rejects_binary() -> None:
    channel = Channel([{"type": "websocket.receive", "bytes": b"bin"}])
    with pytest.raises(WebSocketError, match="二进制"):
        asyncio.run(_socket(channel).receive_text())


# ---------------------------------------------------------------- 路由与分发
def test_router_extracts_path_params_like_http_router() -> None:
    router = WebSocketRouter()

    async def handler(socket: WebSocket) -> None:  # pragma: no cover - 只查匹配
        return None

    router.get("/ws/rooms/{room}", handler)
    matched = router.match("/ws/rooms/lobby")
    assert matched is not None
    assert matched[1] == {"room": "lobby"}
    assert router.match("/ws/rooms/lobby/extra") is None


def test_router_rejects_duplicate_path() -> None:
    router = WebSocketRouter()

    async def handler(socket: WebSocket) -> None:  # pragma: no cover
        return None

    router.get("/ws", handler)
    with pytest.raises(ValueError, match="已注册"):
        router.get("/ws", handler)


def _app(handler: Any) -> WebSocketApp:
    router = WebSocketRouter()
    router.get("/ws", handler)
    return WebSocketApp(router)


def test_app_dispatches_and_closes_normally() -> None:
    channel = Channel([{"type": "websocket.receive", "text": "hi"}])

    async def handler(socket: WebSocket) -> None:
        await socket.accept()
        async for text in socket:
            await socket.send_text(f"echo:{text}")

    scope = {"type": "websocket", "path": "/ws", "headers": [], "query_string": b"", "state": {}}
    asyncio.run(_app(handler)(scope, channel.receive, channel.send))

    assert channel.kinds[0] == "websocket.accept"
    assert "echo:hi" in channel.texts
    # 对端已经断开：再发 close 没有意义（规范里对端也收不到）
    assert channel.close_code == -1


def test_app_closes_when_handler_never_accepts() -> None:
    """handler 忘了 accept 也要收尾，否则连接会悬挂到服务器超时。"""

    async def handler(socket: WebSocket) -> None:
        return None

    channel = Channel()
    scope = {"type": "websocket", "path": "/ws", "headers": [], "query_string": b"", "state": {}}
    asyncio.run(_app(handler)(scope, channel.receive, channel.send))
    assert channel.kinds == ["websocket.close"]


def test_unknown_path_accepts_then_closes_with_policy_violation() -> None:
    """先 accept 再关：直接断 TCP 会让客户端只看到「连接重置」，不知道走错了路径。"""
    channel = Channel()
    scope = {"type": "websocket", "path": "/nope", "headers": [], "query_string": b"", "state": {}}
    asyncio.run(_app(lambda socket: asyncio.sleep(0))(scope, channel.receive, channel.send))
    assert channel.kinds == ["websocket.accept", "websocket.close"]
    assert channel.close_code == CLOSE_POLICY_VIOLATION


def test_handler_exception_closes_with_1011_and_hides_detail() -> None:
    async def handler(socket: WebSocket) -> None:
        await socket.accept()
        raise RuntimeError("数据库密码是 hunter2")

    channel = Channel()
    scope = {"type": "websocket", "path": "/ws", "headers": [], "query_string": b"", "state": {}}
    asyncio.run(_app(handler)(scope, channel.receive, channel.send))

    assert channel.close_code == CLOSE_INTERNAL_ERROR
    # 内部异常文本不能出现在发给对端的消息里
    assert "hunter2" not in json.dumps(channel.sent, ensure_ascii=False)


def test_query_and_principal_are_forwarded() -> None:
    seen: dict[str, Any] = {}

    async def handler(socket: WebSocket) -> None:
        seen["query"] = dict(socket.query)
        seen["principal"] = socket.principal
        await socket.accept()

    channel = Channel()
    scope = {
        "type": "websocket",
        "path": "/ws",
        "headers": [(b"x-trace-id", b"t-1")],
        "query_string": b"token=abc&mode=fast",
        "state": {"apexpilot.principal": "u-1"},
    }
    asyncio.run(_app(handler)(scope, channel.receive, channel.send))
    assert seen["query"] == {"token": "abc", "mode": "fast"}
    assert seen["principal"] == "u-1"


# ---------------------------------------------------------------- 与 HTTP 应用共存
def test_http_app_rejects_websocket_scope_without_websocket_app() -> None:
    app = ApexHttpApp(router=Router())
    channel = Channel()
    scope = {"type": "websocket", "path": "/ws", "headers": [], "query_string": b"", "state": {}}
    with pytest.raises(RuntimeError, match="websocket"):
        asyncio.run(app(scope, channel.receive, channel.send))


def test_http_app_delegates_websocket_scope() -> None:
    async def handler(socket: WebSocket) -> None:
        await socket.accept()
        await socket.send_text("from-ws")

    app = ApexHttpApp(router=Router(), websocket=_app(handler))
    channel = Channel()
    scope = {"type": "websocket", "path": "/ws", "headers": [], "query_string": b"", "state": {}}
    asyncio.run(app(scope, channel.receive, channel.send))

    assert channel.texts == ["from-ws"]


def test_websocket_app_rejects_http_scope() -> None:
    app = WebSocketApp()
    with pytest.raises(RuntimeError, match="websocket"):
        asyncio.run(app({"type": "http", "path": "/"}, Channel().receive, Channel().send))
