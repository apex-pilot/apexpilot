"""事件网关增强：R9（Event.kind）/ R10（重投）/ R11（idempotent）。

断言按 `docs/实施/P3-事件网关增强规格.md` 的验收口径逐条写，重点在三条容易「看起来对」
的地方：kind 与前缀规则的优先级、重投的上限与出列、并发下只执行一次。
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from apexpilot.agentkit import MemoryIdempotencyStore, idempotent
from apexpilot.gateway.event.fanout import EventFanout
from apexpilot.gateway.event.models import DeliveryPolicy
from apexpilot.kernel import SUPPORTED_ABI, Event, EventBus, EventKind, check_compat


# ---------------------------------------------------------------- R9：Event.kind
def test_event_rejects_a_plain_string_kind() -> None:
    """传字符串不自动转换：静默转换会让 typo 变成另一种投递语义。"""
    with pytest.raises(TypeError, match="EventKind"):
        Event(type="domain.order", payload={}, kind="telemetry")  # type: ignore[arg-type]


def test_policy_for_reports_its_basis() -> None:
    fanout = EventFanout()

    by_kind = fanout.policy_for(
        Event(type="domain.order", payload={}, kind=EventKind.TELEMETRY)
    )
    by_topic = fanout.policy_for(Event(type="domain.order", payload={}))

    assert by_kind == (DeliveryPolicy.AT_MOST_ONCE, "kind")
    assert by_topic == (DeliveryPolicy.AT_LEAST_ONCE, "topic")


def test_kind_wins_over_the_domain_prefix() -> None:
    """前缀规则会说「领域事件、不能丢」，但发布方显式声明「它只是打点」——按 kind 走。"""
    fanout = EventFanout(queue_size=1)
    sub = fanout.attach(("domain.",))

    fanout.deliver(Event(type="domain.order", payload={}, kind=EventKind.TELEMETRY))
    fanout.deliver(Event(type="domain.order", payload={}, kind=EventKind.TELEMETRY))

    stats = fanout.stats()
    assert stats.dropped == 1
    assert stats.dropped_by_kind == 1
    assert stats.dropped_by_topic == 0
    assert fanout.pending(sub) == 1
    assert fanout.is_closed(sub) is False


def test_without_kind_the_prefix_rule_still_decides() -> None:
    """不填 kind 时行为与今天完全一致：领域事件满队列断开订阅者，不是丢最旧。"""
    fanout = EventFanout(queue_size=1)
    sub = fanout.attach(("domain.",))

    fanout.deliver(Event(type="domain.order", payload={}))
    fanout.deliver(Event(type="domain.order", payload={}))

    stats = fanout.stats()
    assert stats.dropped == 0
    assert stats.overflowed == 1
    assert fanout.is_closed(sub) is True


def test_telemetry_prefix_drop_is_attributed_to_topic() -> None:
    """按前缀判定的丢弃要记在 topic 上，否则「该改 kind 还是改主题名」就无从判断。"""
    fanout = EventFanout(queue_size=1)
    fanout.attach(("telemetry.",))

    fanout.deliver(Event(type="telemetry.metric", payload={}))
    fanout.deliver(Event(type="telemetry.metric", payload={}))

    stats = fanout.stats()
    assert stats.dropped == 1
    assert stats.dropped_by_topic == 1
    assert stats.dropped_by_kind == 0


def test_domain_kind_on_a_telemetry_named_topic_is_delivered_at_least_once() -> None:
    """反方向也要成立：主题名叫 telemetry.*，但声明是领域事件 → 不能悄悄丢。"""
    fanout = EventFanout(queue_size=1)
    sub = fanout.attach(("telemetry.",))

    fanout.deliver(Event(type="telemetry.audit", payload={}, kind=EventKind.DOMAIN))
    fanout.deliver(Event(type="telemetry.audit", payload={}, kind=EventKind.DOMAIN))

    stats = fanout.stats()
    assert stats.dropped == 0
    assert stats.overflowed == 1
    assert fanout.is_closed(sub) is True


# ---------------------------------------------------------------- R10：重投
def _publish_and_fail(bus: EventBus, *, topic: str = "domain.order") -> None:
    def handler(event: Event) -> None:
        raise RuntimeError("boom")

    bus.subscribe(topic, handler)
    bus.publish(topic, {})


def test_redeliver_gives_up_after_max_attempts() -> None:
    bus = EventBus("app")
    _publish_and_fail(bus)

    first = bus.redeliver(limit=10, max_attempts=2)
    assert first.attempted == 1
    assert first.failed == 1
    assert first.remaining == 1
    assert bus.dead_letters()[0].attempts == 1
    assert bus.dead_letters()[0].exhausted is False

    second = bus.redeliver(limit=10, max_attempts=2)
    assert second.failed == 1
    assert second.exhausted == 1
    assert bus.dead_letters()[0].attempts == 2
    assert bus.dead_letters()[0].exhausted is True

    third = bus.redeliver(limit=10, max_attempts=2)
    assert third.attempted == 0, "已 exhausted 的死信不该再被选中"


def test_redeliver_success_removes_the_dead_letter() -> None:
    bus = EventBus("app")
    broken = {"on": True}

    def handler(event: Event) -> None:
        if broken["on"]:
            raise RuntimeError("first time")

    bus.subscribe("domain.order", handler)
    bus.publish("domain.order", {})
    assert len(bus.dead_letters()) == 1

    broken["on"] = False
    report = bus.redeliver()

    assert report.succeeded == 1
    assert report.remaining == 0
    assert bus.dead_letters() == (), "成功过的死信不能留着被下次再跑一遍"


def test_redeliver_marks_exhausted_when_the_handler_is_gone() -> None:
    """handler 已注销：标 exhausted 并计入 skipped，而不是永远赖在列表里。"""
    bus = EventBus("app")

    def handler(event: Event) -> None:
        raise RuntimeError("boom")

    bus.subscribe("domain.order", handler)
    bus.publish("domain.order", {})
    bus.unsubscribe("domain.order", handler)

    report = bus.redeliver()

    assert report.skipped == 1
    assert report.attempted == 1
    assert bus.dead_letters()[0].exhausted is True


def test_redeliver_limit_caps_one_call() -> None:
    bus = EventBus("app")

    def handler(event: Event) -> None:
        raise RuntimeError("boom")

    bus.subscribe("domain.order", handler)
    for _ in range(5):
        bus.publish("domain.order", {})

    report = bus.redeliver(limit=2, max_attempts=5)

    assert report.attempted == 2
    assert report.remaining == 5


def test_redeliver_validates_its_bounds() -> None:
    bus = EventBus("app")

    with pytest.raises(ValueError, match="limit"):
        bus.redeliver(limit=0)
    with pytest.raises(ValueError, match="max_attempts"):
        bus.redeliver(max_attempts=0)


def test_redeliver_does_not_leak_an_exception_to_the_caller() -> None:
    """与 publish 同口径：重投失败只更新死信，不外抛。"""
    bus = EventBus("app")
    _publish_and_fail(bus)

    report = bus.redeliver()  # 不应抛

    assert report.failed == 1


# ---------------------------------------------------------------- R11：idempotent
def test_sync_calls_with_the_same_key_run_once() -> None:
    calls: list[int] = []

    @idempotent
    def double(value: int) -> int:
        calls.append(value)
        return value * 2

    assert double(3) == 6
    assert double(3) == 6
    assert double(4) == 8

    assert calls == [3, 4]


def test_sync_concurrent_calls_with_one_key_run_once() -> None:
    calls: list[int] = []
    barrier = threading.Barrier(8)

    @idempotent(key=lambda value: f"k:{value}")
    def slow(value: int) -> int:
        calls.append(value)
        time.sleep(0.02)
        return value

    results: list[int] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        outcome = slow(7)
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert calls == [7], "同 key 并发必须只真正执行一次"
    assert results == [7] * 8


def test_async_concurrent_calls_with_one_key_run_once() -> None:
    calls: list[str] = []

    @idempotent(key=lambda key: key)
    async def slow(key: str) -> str:
        calls.append(key)
        await asyncio.sleep(0.01)
        return key.upper()

    async def run() -> list[str]:
        return await asyncio.gather(*[slow("a") for _ in range(10)])

    results = asyncio.run(run())

    assert calls == ["a"]
    assert set(results) == {"A"}


def test_failure_is_not_cached() -> None:
    """第一次抛异常就写缓存的话，重试语义直接失效。"""
    attempts: list[int] = []

    @idempotent(key=lambda: "same")
    def flaky() -> str:
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("第一次失败")
        return "ok"

    with pytest.raises(RuntimeError):
        flaky()

    assert flaky() == "ok"
    assert len(attempts) == 2


def test_ttl_expiry_allows_a_second_execution() -> None:
    calls: list[int] = []

    @idempotent(key=lambda: "k", ttl=0.05)
    def once() -> int:
        calls.append(1)
        return len(calls)

    assert once() == 1
    assert once() == 1
    time.sleep(0.06)
    assert once() == 2
    assert len(calls) == 2


def test_a_shared_store_dedupes_across_two_functions() -> None:
    """同一业务键走两条路径时，要能被同一张去重表拦住。"""
    store = MemoryIdempotencyStore()
    calls: list[str] = []

    @idempotent(key=lambda key: key, store=store)
    def path_a(key: str) -> str:
        calls.append("a")
        return "a"

    @idempotent(key=lambda key: key, store=store)
    def path_b(key: str) -> str:
        calls.append("b")
        return "b"

    assert path_a("order-1") == "a"
    assert path_b("order-1") == "a", "同 key 在另一条路径上也应命中已有结果"
    assert calls == ["a"]


def test_ttl_must_be_positive() -> None:
    with pytest.raises(ValueError, match="ttl"):

        @idempotent(ttl=0)
        def noop() -> None: ...


# ---------------------------------------------------------------- ABI minor
def test_abi_is_bumped_and_old_plugins_still_load() -> None:
    """抬 minor 的含义：1.0 插件装进 1.1 宿主仍然通过，反过来不行。"""
    assert SUPPORTED_ABI == (1, 1)
    assert check_compat("1.0", host_abi=SUPPORTED_ABI).ok is True
    assert check_compat("1.1", host_abi=(1, 0)).ok is False
