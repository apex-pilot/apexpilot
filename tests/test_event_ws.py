"""事件订阅的 WebSocket 面（Q-16）。

守两条**跨传输**的契约，这是本模块存在的理由：

1. 同一条 ``domain`` 事件，SSE 的 ``id:`` 与 WS 的 ``seq`` **完全相等**——
   两个数字一旦分家，客户端换传输就会漏读或重读；
2. 断开重连后不重不丢：WS 用首帧 ``resume_from`` 续推，与 SSE 的
   ``Last-Event-ID`` 指向同一个 offset 空间。

其余是"容易写错但静默"的边界：未授权不该先 accept、白名单外不该建流、
首帧超时不能一直占着订阅句柄。
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import suppress
from typing import Any, Callable, Optional

from apexpilot.adapters.http import WebSocketApp, WebSocketRouter
from apexpilot.gateway.event import EventGateway, mount_events_ws
from apexpilot.kernel.event import EventBus
from apexpilot.kernel.policy import Principal


# ---------------------------------------------------------------------- 桩
class _MemoryStore:
    """最小的 EventStore：append 返回 1-based offset，read_since 按顺序读。"""

    def __init__(self) -> None:
        self.items: list[Any] = []

    def append(self, event: Any) -> int:
        self.items.append(event)
        return len(self.items)

    def read_since(self, offset: int, limit: int) -> list[Any]:
        return self.items[offset : offset + limit]


def _gateway(store: Optional[_MemoryStore] = None, **kwargs: Any) -> EventGateway:
    bus = EventBus(app_id="test", store=store)
    kwargs.setdefault("allowed_topics", ("domain.", "telemetry."))
    kwargs.setdefault("poll_interval", 0.005)
    return EventGateway(bus, **kwargs)


#: 具备订阅权限的默认主体（网关默认要求 ``event:subscribe``）。
_SUBSCRIBER = Principal(subject_id="alice", scopes=frozenset({"event:subscribe"}))


def _scope(
    *,
    path: str = "/events/ws",
    query: str = "",
    principal: Optional[Principal] = _SUBSCRIBER,
) -> dict[str, Any]:
    return {
        "type": "websocket",
        "path": path,
        "query_string": query.encode("latin-1"),
        "headers": [],
        # WebSocketApp 从这里取身份（IdentityMiddleware 在 HTTP 侧做的事）
        "state": {} if principal is None else {"apexpilot.principal": principal},
    }


class Session:
    """最小 ASGI websocket 会话：跑起 app，收集服务端发出的消息。"""

    def __init__(self, app: Any, scope: dict[str, Any]) -> None:
        self.app = app
        self.scope = scope
        self.sent: list[dict[str, Any]] = []
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._task: Optional[asyncio.Task[Any]] = None

    async def start(self) -> "Session":
        self._task = asyncio.create_task(self.app(self.scope, self._receive, self._send))
        return self

    async def push(self, text: str) -> None:
        await self._queue.put({"type": "websocket.receive", "text": text})

    async def _receive(self) -> dict[str, Any]:
        return await self._queue.get()

    async def _send(self, message: dict[str, Any]) -> None:
        self.sent.append(message)

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await self._task

    # ------------------------------------------------------------------ 断言用
    def frames(self) -> list[dict[str, Any]]:
        """服务端发出的业务帧（hello / event / error / pong）。"""
        return [
            json.loads(item["text"])
            for item in self.sent
            if item.get("type") == "websocket.send"
        ]

    def closes(self) -> list[dict[str, Any]]:
        return [item for item in self.sent if item.get("type") == "websocket.close"]

    def accepted(self) -> bool:
        return any(item.get("type") == "websocket.accept" for item in self.sent)

    async def wait_for(self, predicate: Callable[[], bool], timeout: float = 2.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            await asyncio.sleep(0.005)
        raise AssertionError(f"等待超时；已发帧={self.frames()} 原始={self.sent}")


def _sse_ids(gateway: EventGateway, *, topics: tuple[str, ...], limit: int) -> list[int]:
    """读 SSE 帧并抽出 ``id:``（= offset = WS 的 seq）。"""

    async def _run() -> list[int]:
        ids: list[int] = []
        async for chunk in gateway.stream(topics=topics):
            for line in chunk.decode("utf-8").splitlines():
                if line.startswith("id: "):
                    ids.append(int(line[4:]))
            if len(ids) >= limit:
                break
        return ids

    return asyncio.run(asyncio.wait_for(_run(), timeout=2.0))


def _app(gateway: EventGateway, **kwargs: Any) -> WebSocketApp:
    app = WebSocketApp(WebSocketRouter())
    mount_events_ws(app.router, gateway, **kwargs)
    return app


# ---------------------------------------------------------------- 门禁断言 1
def test_ws_and_sse_report_the_same_seq() -> None:
    """同一条事件：SSE 的 ``id:`` == WS 的 ``seq``（跨传输的唯一续推依据）。"""
    store = _MemoryStore()
    gateway = _gateway(store)
    for index in range(3):
        gateway.publish("domain.order", {"i": index})

    sse = _sse_ids(gateway, topics=("domain.order",), limit=2)

    async def scenario() -> list[dict[str, Any]]:
        session = await Session(_app(gateway), _scope(query="topics=domain.order")).start()
        try:
            await session.wait_for(lambda: len(session.frames()) >= 3)  # hello + 2 event
        finally:
            await session.stop()
        return session.frames()

    frames = asyncio.run(scenario())
    ws_seqs = [frame["seq"] for frame in frames if frame["type"] == "event"]
    assert sse == [1, 2]
    # WS 会把 3 条补完（我们只等了 2 条），关键是**逐个相等**：同一个 offset 空间
    assert ws_seqs[:2] == sse


def test_ws_hello_tells_whether_replay_is_available() -> None:
    """WS 没有响应头，能否补课只能靠首帧说明——与 SSE 的 x-event-replay 同一口径。"""
    with_store = _MemoryStore()
    gateway = _gateway(with_store)

    async def scenario(gw: EventGateway) -> dict[str, Any]:
        session = await Session(_app(gw), _scope(query="topics=domain.order")).start()
        try:
            await session.wait_for(lambda: bool(session.frames()))
        finally:
            await session.stop()
        return session.frames()[0]

    hello = asyncio.run(scenario(gateway))
    assert hello["type"] == "hello"
    assert hello["replay"] == "offset"

    no_store = _gateway()
    hello2 = asyncio.run(scenario(no_store))
    # 没有 store 时如实说 none，并让 seq 为 null（0 会被误读成"第 0 条之后还有"）
    assert hello2["replay"] == "none"


# ---------------------------------------------------------------- 门禁断言 2
def test_resume_from_first_frame_does_not_repeat() -> None:
    """首帧 ``{"resume_from": 2}`` 只补 seq=3：断开重连不重复。"""
    store = _MemoryStore()
    gateway = _gateway(store)
    for index in range(3):
        gateway.publish("domain.order", {"i": index})

    async def scenario() -> list[dict[str, Any]]:
        session = await Session(_app(gateway), _scope()).start()
        try:
            await session.push(json.dumps({"topics": "domain.order", "resume_from": 2}))
            await session.wait_for(
                lambda: any(f.get("type") == "event" for f in session.frames())
            )
        finally:
            await session.stop()
        return session.frames()

    frames = asyncio.run(scenario())
    assert frames[0]["type"] == "hello"
    assert frames[0]["cursor"] == 2
    assert [f["seq"] for f in frames if f["type"] == "event"] == [3]


def test_resume_from_query_also_works() -> None:
    store = _MemoryStore()
    gateway = _gateway(store)
    gateway.publish("domain.order", {"i": 0})
    gateway.publish("domain.order", {"i": 1})

    async def scenario() -> list[dict[str, Any]]:
        session = await Session(
            _app(gateway), _scope(query="topics=domain.order&resume_from=1")
        ).start()
        try:
            await session.wait_for(
                lambda: any(f.get("type") == "event" for f in session.frames())
            )
        finally:
            await session.stop()
        return session.frames()

    frames = asyncio.run(scenario())
    assert [f["seq"] for f in frames if f["type"] == "event"] == [2]


def test_live_events_are_pushed_after_replay() -> None:
    """补课与实时是同一条流：先补历史，再推新发布的一条。"""
    store = _MemoryStore()
    gateway = _gateway(store)
    gateway.publish("domain.order", {"i": 0})

    async def scenario() -> list[dict[str, Any]]:
        session = await Session(_app(gateway), _scope(query="topics=domain.order")).start()
        try:
            await session.wait_for(
                lambda: any(f.get("type") == "event" for f in session.frames())
            )
            gateway.publish("domain.order", {"i": 1})
            await session.wait_for(
                lambda: len([f for f in session.frames() if f["type"] == "event"]) >= 2
            )
        finally:
            await session.stop()
        return session.frames()

    frames = asyncio.run(scenario())
    assert [f["payload"]["i"] for f in frames if f["type"] == "event"] == [0, 1]
    assert [f["seq"] for f in frames if f["type"] == "event"] == [1, 2]


# ------------------------------------------------------------------ 边界
def test_missing_scope_is_rejected_before_accept() -> None:
    """未授权不能先 accept：否则客户端以为连上了，随后只看到莫名其妙的断开。"""
    gateway = _gateway()
    principal = Principal(subject_id="alice", scopes=frozenset({"chat"}))

    async def scenario() -> Session:
        session = await Session(
            _app(gateway), _scope(query="topics=domain.order", principal=principal)
        ).start()
        await session.wait_for(lambda: bool(session.closes()))
        await session.stop()
        return session

    session = asyncio.run(scenario())
    assert session.accepted() is False
    close = session.closes()[0]
    assert close["code"] == 1008
    assert "event:subscribe" in close["reason"]


def test_topic_outside_whitelist_is_rejected() -> None:
    gateway = _gateway()

    async def scenario() -> Session:
        session = await Session(_app(gateway), _scope(query="topics=internal.secret")).start()
        await session.wait_for(lambda: bool(session.closes()))
        await session.stop()
        return session

    session = asyncio.run(scenario())
    assert session.accepted() is False
    assert session.closes()[0]["code"] == 1008


def test_bad_topic_in_first_frame_reports_error_then_closes() -> None:
    """首帧分支只能 accept 之后再判：坏参数用 error 帧 + 1008 表达。"""
    gateway = _gateway()

    async def scenario() -> Session:
        session = await Session(_app(gateway), _scope()).start()
        await session.push(json.dumps({"topics": "*"}))
        await session.wait_for(lambda: bool(session.closes()))
        await session.stop()
        return session

    session = asyncio.run(scenario())
    errors = [f for f in session.frames() if f["type"] == "error"]
    assert errors and errors[0]["code"] == "bad_request"
    assert session.closes()[0]["code"] == 1008


def test_handshake_timeout_closes_the_connection() -> None:
    gateway = _gateway()

    async def scenario() -> Session:
        session = await Session(_app(gateway, handshake_timeout=0.05), _scope()).start()
        await session.wait_for(lambda: bool(session.closes()))
        await session.stop()
        return session

    session = asyncio.run(scenario())
    errors = [f for f in session.frames() if f["type"] == "error"]
    assert errors and errors[0]["code"] == "handshake_timeout"


def test_ping_gets_pong() -> None:
    """控制通道：ping 必须回 pong，否则客户端心跳超时会误判断线。"""
    gateway = _gateway()

    async def scenario() -> Session:
        session = await Session(_app(gateway), _scope(query="topics=domain.order")).start()
        try:
            await session.wait_for(lambda: bool(session.frames()))  # hello
            await session.push("ping")
            await session.wait_for(lambda: any(f["type"] == "pong" for f in session.frames()))
        finally:
            await session.stop()
        return session

    session = asyncio.run(scenario())
    assert any(f["type"] == "pong" for f in session.frames())


def test_scope_gate_can_be_disabled_explicitly() -> None:
    """``require_scope=""`` 表示不校验（宿主已在外层拦过）。"""
    gateway = _gateway()

    async def scenario() -> Session:
        session = await Session(
            _app(gateway, require_scope=""), _scope(query="topics=domain.order")
        ).start()
        try:
            await session.wait_for(lambda: bool(session.frames()))
        finally:
            await session.stop()
        return session

    session = asyncio.run(scenario())
    assert session.accepted() is True
    assert session.frames()[0]["type"] == "hello"
