"""事件网关：白名单、背压、续推、SSE 端点。

三块各守一件事：

- **白名单**守「不把内部事件广播出去」——``EventBus`` 支持通配，对外必须收窄；
- **背压**守「慢订阅者拖不垮发布方」——domain 满了断开、telemetry 满了丢旧；
- **续推**守「至少一次」——靠 store 的 offset，没 store 就明确降级，不假装。

时序相关一律注入 ``poll_interval``（毫秒级），不靠 sleep 撞运气。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Optional

import pytest

from apexpilot.adapters.http import Router, create_asgi_app
from apexpilot.gateway.event import (
    DeliveryPolicy,
    EventFanout,
    EventGateway,
    InvalidLastEventIdError,
    SubscriberConfig,
    TopicNotAllowedError,
    mount_events,
    parse_offset,
)
from apexpilot.kernel.event import EventBus


class _MemoryStore:
    """最小的 EventStore：append 返回 1-based offset，read_since 按顺序读。"""

    def __init__(self) -> None:
        self.items: list[Any] = []
        self.fail_append = False

    def append(self, event: Any) -> int:
        if self.fail_append:
            raise RuntimeError("存储挂了")
        self.items.append(event)
        return len(self.items)

    def read_since(self, offset: int, limit: int) -> list[Any]:
        return self.items[offset : offset + limit]


def _bus(store: Optional[_MemoryStore] = None) -> EventBus:
    return EventBus(app_id="test", store=store)


def _gateway(bus: EventBus, **kwargs: Any) -> EventGateway:
    kwargs.setdefault("allowed_topics", ("domain.", "telemetry."))
    kwargs.setdefault("poll_interval", 0.005)
    return EventGateway(bus, **kwargs)


def _frames(
    gateway: EventGateway, *, topics: tuple[str, ...], limit: int, **kwargs: Any
) -> list[str]:
    """收够 ``limit`` 帧就停，超时算失败（而不是挂住整个测试）。"""

    async def _run() -> list[str]:
        collected: list[str] = []
        async for chunk in gateway.stream(topics=topics, **kwargs):
            collected.append(chunk.decode("utf-8"))
            if len(collected) >= limit:
                break
        return collected

    return asyncio.run(asyncio.wait_for(_run(), timeout=2.0))


def _request(
    app: Any, method: str, path: str, *, query: str = "", headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], list[dict[str, Any]]]:
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": query.encode("latin-1"),
        "headers": [
            (k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()
        ],
    }
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    # SSE 是**无限流**：它有头有 chunk 但永远不会自然结束，直接 await app() 会挂死。
    # 超时不是失败——拿到已发的内容（头 + 若干 chunk）就够断言了。
    try:
        asyncio.run(asyncio.wait_for(app(scope, receive, send), timeout=0.15))
    except (TimeoutError, asyncio.TimeoutError):
        pass
    start = next(m for m in sent if m["type"] == "http.response.start")
    response_headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in start["headers"]}
    return start["status"], response_headers, sent


# ---------------------------------------------------------------- 白名单


def test_allows_topic_inside_the_prefix() -> None:
    """#1 前缀内允许。"""
    gateway = _gateway(_bus())

    assert gateway.validate_topics("domain.order") == ("domain.order",)
    assert gateway.validate_topics("domain.order,telemetry.tick") == (
        "domain.order",
        "telemetry.tick",
    )


def test_rejects_topic_outside_the_whitelist() -> None:
    """#2 白名单外拒。"""
    gateway = _gateway(_bus())

    with pytest.raises(TopicNotAllowedError, match="不允许"):
        gateway.validate_topics("internal.tool")


def test_rejects_wildcard() -> None:
    """#3 通配符一律拒：它是内部能力，对外暴露等于全量泄露。"""
    gateway = _gateway(_bus(), allowed_topics=("domain.", "*"))

    with pytest.raises(TopicNotAllowedError):
        gateway.validate_topics("*")


def test_prefix_match_is_strict() -> None:
    """#4 真前缀：``domainx`` 不能被 ``domain`` 命中，否则白名单形同虚设。"""
    gateway = _gateway(_bus(), allowed_topics=("domain",))

    assert gateway.validate_topics("domain.order") == ("domain.order",)
    with pytest.raises(TopicNotAllowedError):
        gateway.validate_topics("domainx.order")


def test_empty_whitelist_rejects_everything() -> None:
    """#5 默认拒绝：没配白名单就什么都订阅不了（不是默认放行）。"""
    gateway = _gateway(_bus(), allowed_topics=())

    with pytest.raises(TopicNotAllowedError, match="未配置"):
        gateway.validate_topics("domain.order")


# ---------------------------------------------------------------- 分发与背压


def test_subscriber_receives_matching_event() -> None:
    """#6 订阅后 publish → 队列收到。"""
    bus = _bus()
    gateway = _gateway(bus)
    sub = gateway.subscribe(("domain.order",))
    try:
        bus.publish("domain.order.created", {"id": "o-1"})
        drained = gateway._fanout.drain(sub)  # 白盒：直接看队列
    finally:
        gateway.detach(sub)

    assert [event.type for event in drained] == ["domain.order.created"]


def test_non_matching_topic_is_not_queued() -> None:
    """#7 topic 不匹配的事件不进队列。"""
    bus = _bus()
    gateway = _gateway(bus)
    sub = gateway.subscribe(("domain.order",))
    try:
        bus.publish("domain.cart.created", {"id": "c-1"})
        drained = gateway._fanout.drain(sub)
    finally:
        gateway.detach(sub)

    assert drained == []


def test_telemetry_backpressure_drops_oldest() -> None:
    """#8 观测类队列满 → 丢最旧、dropped 增加、订阅者仍活着。"""
    fanout = EventFanout(queue_size=2)
    sub = fanout.attach(("telemetry.",))
    bus = _bus()
    bus.subscribe("*", fanout.deliver)
    try:
        for index in range(5):
            bus.publish("telemetry.tick", {"i": index})
        stats = fanout.stats()
        drained = fanout.drain(sub)
    finally:
        bus.unsubscribe("*", fanout.deliver)

    assert [event.payload["i"] for event in drained] == [3, 4]
    assert stats.dropped == 3
    assert stats.overflowed == 0
    assert sub.closed is False


def test_domain_backpressure_closes_subscriber() -> None:
    """#9 领域类队列满 → 断开订阅者，而不是悄悄丢。"""
    fanout = EventFanout(queue_size=2)
    sub = fanout.attach(("domain.",))
    bus = _bus()
    bus.subscribe("*", fanout.deliver)
    try:
        for index in range(3):
            bus.publish("domain.order.created", {"i": index})
        stats = fanout.stats()
    finally:
        bus.unsubscribe("*", fanout.deliver)

    assert sub.closed is True
    assert stats.overflowed == 1
    assert stats.dropped == 0


def test_closed_subscriber_stream_ends() -> None:
    """#10 被断开的订阅者，流立即结束（不会永久挂住）。

    队列只有 1 格，订阅者刚 deque 走一条、发布方又灌 5 条 → 挤爆 → 断开。
    流必须自己收尾（``return``，走 ``finally`` detach），而不是等客户端超时。
    """
    bus = _bus()
    gateway = _gateway(bus, queue_size=1)

    async def _run() -> int:
        async def _publisher() -> None:
            # 等流把订阅者登记好再灌；**一次连发**——中间留间隔的话
            # 消费者每轮都会把队列清空，队列就永远不满，「断开」也就测不到
            await asyncio.sleep(0.01)
            for index in range(3):
                bus.publish("domain.order.created", {"i": index})

        task = asyncio.ensure_future(_publisher())
        received = 0
        try:
            async for _chunk in gateway.stream(topics=("domain.",), poll_interval=0.002):
                received += 1
        finally:
            task.cancel()
        return received

    # 必须靠超时兜底：真的挂住时测试要失败而不是卡死
    received = asyncio.run(asyncio.wait_for(_run(), timeout=3.0))

    assert received >= 1
    assert gateway.stats()["overflowed"] >= 1


def test_publish_does_not_block_when_queue_is_full() -> None:
    """#11 分发不阻塞：队列满时 publish 立即返回（发布方绝不被订阅者拖住）。"""
    fanout = EventFanout(queue_size=1)
    fanout.attach(("domain.",))
    bus = _bus()
    bus.subscribe("*", fanout.deliver)
    try:
        started = time.monotonic()
        for index in range(50_000):
            bus.publish("domain.order.created", {"i": index})
        elapsed = time.monotonic() - started
    finally:
        bus.unsubscribe("*", fanout.deliver)

    assert elapsed < 2.0, f"5 万次发布用了 {elapsed:.2f}s，说明分发在阻塞"


def test_detached_subscriber_stops_receiving() -> None:
    """#12 注销后不再收到事件（handler 真的被摘掉）。"""
    bus = _bus()
    gateway = _gateway(bus)
    sub = gateway.subscribe(("domain.",))
    gateway.detach(sub)

    bus.publish("domain.order.created", {"id": "o-1"})

    assert gateway._fanout.drain(sub) == []
    assert gateway.stats()["subscribers"] == 0


# ---------------------------------------------------------------- 续推


def test_replays_history_after_last_event_id() -> None:
    """#13 有 store 时先补课：``cursor=0`` 拿到全部历史，且每帧带 ``id:``。"""
    store = _MemoryStore()
    bus = _bus(store)
    gateway = _gateway(bus)
    bus.publish("domain.order.created", {"i": 1})
    bus.publish("domain.order.paid", {"i": 2})

    frames = _frames(gateway, topics=("domain.order",), limit=2, cursor=0)

    assert len(frames) == 2
    assert frames[0].startswith("id: 1\n")
    assert frames[1].startswith("id: 2\n")
    assert '"i": 1' in frames[0]


def test_resume_from_offset_skips_old_events() -> None:
    """``cursor`` 之后的才推——这是「至少一次」不重读已确认部分的实现。"""
    store = _MemoryStore()
    bus = _bus(store)
    gateway = _gateway(bus)
    for index in range(1, 4):
        bus.publish("domain.order.created", {"i": index})

    frames = _frames(gateway, topics=("domain.order",), limit=1, cursor=2)

    assert frames[0].startswith("id: 3\n")


def test_without_store_replay_is_unavailable() -> None:
    """#14 无 store 时明确降级：不假装能补课，帧里也不给假 ``id:``。

    无 store 的事件在订阅者登记**之前**发布就丢了（这是「最多一次」的必然代价），
    所以必须在流跑起来之后再发——这点与有 store 的补课语义正好相反。
    """
    bus = _bus()
    gateway = _gateway(bus)

    assert gateway.replay_available is False

    async def _run() -> str:
        async def _push() -> None:
            await asyncio.sleep(0.02)
            bus.publish("domain.order.created", {"i": 1})

        push_task = asyncio.ensure_future(_push())
        try:
            async for chunk in gateway.stream(topics=("domain.order",), poll_interval=0.002):
                return chunk.decode("utf-8")
        finally:
            await push_task
        raise AssertionError("没收到任何帧")

    frame = asyncio.run(asyncio.wait_for(_run(), timeout=2.0))

    assert not frame.startswith("id:")
    assert '"i": 1' in frame


def test_invalid_last_event_id_is_rejected() -> None:
    """#15 非法 Last-Event-ID → 明确报错，而不是当成 0 悄悄重放。"""
    assert parse_offset(None) == 0
    assert parse_offset("7") == 7
    assert parse_offset(7) == 7

    with pytest.raises(InvalidLastEventIdError):
        parse_offset("-1")
    with pytest.raises(InvalidLastEventIdError):
        parse_offset("abc")


def test_replay_respects_topic_and_tenant_filters() -> None:
    """补课路径也要过滤——只过滤实时那条，会出现「补课多推」（实测踩过）。"""
    store = _MemoryStore()
    bus = _bus(store)
    gateway = _gateway(bus)
    bus.publish("domain.order.created", {"tenant": "acme", "i": 1})
    bus.publish("telemetry.tick", {"i": 2})
    bus.publish("domain.order.other", {"tenant": "globex", "i": 3})

    frames = _frames(gateway, topics=("domain.order",), limit=1, cursor=0, tenant="acme")

    assert len(frames) == 1
    assert '"i": 1' in frames[0]


# ---------------------------------------------------------------- SSE 端点


def test_mount_returns_event_stream_headers() -> None:
    """#16 端点返回 ``text/event-stream`` 且带 ``x-event-replay`` 头。"""
    bus = _bus(_MemoryStore())
    gateway = _gateway(bus)
    router = Router()
    mount_events(router, gateway, require_scope="")
    app = create_asgi_app(router=router)

    status, headers, _ = _request(app, "GET", "/events", query="topics=domain.order")

    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")
    assert headers["x-event-replay"] == "offset"
    assert headers["cache-control"] == "no-cache"


def test_without_store_replay_header_says_none() -> None:
    gateway = _gateway(_bus())
    router = Router()
    mount_events(router, gateway, require_scope="")
    app = create_asgi_app(router=router)

    _, headers, _ = _request(app, "GET", "/events", query="topics=domain.order")

    assert headers["x-event-replay"] == "none"


def test_endpoint_requires_scope() -> None:
    """#17 缺 scope → 403（不是 200 后面跟一条空流）。"""
    gateway = _gateway(_bus())
    router = Router()
    mount_events(router, gateway)
    app = create_asgi_app(router=router)

    status, _, _ = _request(app, "GET", "/events", query="topics=domain.order")

    assert status == 403


def test_endpoint_rejects_bad_topic_before_headers() -> None:
    """#18 非法 topic 在**发头之前**返回 400。"""
    gateway = _gateway(_bus())
    router = Router()
    mount_events(router, gateway, require_scope="")
    app = create_asgi_app(router=router)

    status, _, messages = _request(app, "GET", "/events", query="topics=internal.tool")

    assert status == 400
    body = b"".join(m["body"] for m in messages if m["type"] == "http.response.body")
    assert b"bad_request" in body


def test_frame_format_carries_id_event_and_data() -> None:
    """#19 帧格式：``id:`` + ``event:`` + ``data:`` + 空行（缺 ``id:`` 就没法续推）。"""
    store = _MemoryStore()
    bus = _bus(store)
    gateway = _gateway(bus)
    bus.publish("domain.order.created", {"i": 1})

    frame = _frames(gateway, topics=("domain.order",), limit=1, cursor=0)[0]

    assert frame.startswith("id: 1\nevent: event\ndata: ")
    assert frame.endswith("\n\n")


# ---------------------------------------------------------------- 统计


def test_stats_match_operations() -> None:
    """#20 统计与操作对得上。"""
    bus = _bus()
    gateway = _gateway(bus, queue_size=1)
    sub = gateway.subscribe(("domain.",))
    bus.publish("domain.order.created", {"i": 1})
    stats = gateway.stats()
    gateway.detach(sub)

    assert stats["subscribers"] == 1
    assert stats["delivered"] == 1
    assert stats["replay"] == "none"
    assert gateway.stats()["subscribers"] == 0


def test_subscribers_are_isolated() -> None:
    """#21 A 被断开不影响 B。"""
    fanout = EventFanout(queue_size=1)
    domain_sub = fanout.attach(("domain.",))
    telemetry_sub = fanout.attach(("telemetry.",))
    bus = _bus()
    bus.subscribe("*", fanout.deliver)
    try:
        for index in range(3):
            bus.publish("domain.order.created", {"i": index})
        bus.publish("telemetry.tick", {"i": 99})
        telemetry_frames = fanout.drain(telemetry_sub)
    finally:
        bus.unsubscribe("*", fanout.deliver)

    assert domain_sub.closed is True
    assert telemetry_sub.closed is False
    assert len(telemetry_frames) == 1


def test_close_unsubscribes_from_bus() -> None:
    """关闭后总线 handler 被摘掉：不再分发（否则每次重建网关都漏一个）。"""
    bus = _bus()
    gateway = _gateway(bus)
    gateway.close()

    bus.publish("domain.order.created", {"i": 1})

    assert gateway.stats()["delivered"] == 0


def test_subscriber_config_validates() -> None:
    with pytest.raises(ValueError, match="topics"):
        SubscriberConfig(topics=())
    with pytest.raises(ValueError, match="queue_size"):
        SubscriberConfig(topics=("domain.",), queue_size=0)
    with pytest.raises(ValueError, match="poll_interval"):
        SubscriberConfig(topics=("domain.",), poll_interval=0)


def test_default_policy_classifies_by_prefix() -> None:
    from apexpilot.gateway.event import default_policy_of

    assert default_policy_of("telemetry.tick") is DeliveryPolicy.AT_MOST_ONCE
    assert default_policy_of("metric.latency") is DeliveryPolicy.AT_MOST_ONCE
    assert default_policy_of("domain.order.created") is DeliveryPolicy.AT_LEAST_ONCE


# ------------------------------------------------- 全量订阅（宿主内部通道用）


def test_star_covers_everything_for_internal_subscribers() -> None:
    """宿主自己的全局通道要收全量：数据流里事件名不成体系，逐命名空间列举写不全。"""
    from apexpilot.gateway.event import covers, matches_topic

    assert covers("*", "FILE_CHANGED")
    assert covers("*", "task.started")
    assert matches_topic(("*",), "any.thing.at.all")


def test_star_is_still_rejected_for_external_subscribers() -> None:
    """`*` 的拒绝发生在白名单那一关——外部 client 传它就报错，走不到 covers。"""
    from apexpilot.gateway.event import EventGateway, TopicNotAllowedError

    bus = EventBus(app_id="t")
    gateway = EventGateway(bus, allowed_topics=("task", "runtime"))

    with pytest.raises(TopicNotAllowedError):
        gateway.validate_topics("*")


async def test_pre_subscribed_subscriber_does_not_miss_events_in_the_window() -> None:
    """接入点与消费点分开时：先建订阅者，再启动消费，中间的事件不能丢。

    宿主里这两件事天然不同步：连接进来那一刻就登记订阅，推送任务要等事件循环调度。
    订阅若等到流开始迭代才发生，这个窗口里的事件已经分发过去了 —— 表现为
    「刚连上就发的第一条事件偶尔收不到」。
    """
    from apexpilot.gateway.event import EventGateway, Subscriber

    bus = EventBus(app_id="t")
    gateway = EventGateway(bus, allowed_topics=("task",))

    sub: Subscriber = gateway.subscribe(("task",))
    bus.publish("task.started", {"n": 1})  # 消费还没开始，事件已经在队列里

    seen = []

    async def consume():
        async for event in gateway.astream_events(topics=("task",), sub=sub):
            seen.append(event.type)
            return

    await asyncio.wait_for(consume(), timeout=2)
    assert seen == ["task.started"]


async def test_stream_rejects_mismatched_subscriber_topics() -> None:
    from apexpilot.gateway.event import EventGateway

    bus = EventBus(app_id="t")
    gateway = EventGateway(bus, allowed_topics=("task", "runtime"))
    sub = gateway.subscribe(("task",))

    with pytest.raises(ValueError):
        async for _ in gateway.astream_events(topics=("runtime",), sub=sub):
            break
