"""``kernel/metering`` 的行为验证。

重点在三处容易做错的地方：配额判定的边界（用满算不算超）、聚合维度的隔离
（租户 A 的用量不能算到 B 头上）、以及落库失败时的降级（不抛但可观测）。
"""

from __future__ import annotations

import threading

import pytest

from apexpilot.kernel.metering import (
    Meter,
    MeteringError,
    Quota,
    QuotaExceededError,
    UsageEvent,
    UsageTotal,
)
from apexpilot.kernel.metering.errors import MeteringError as ErrorsModuleExport


# ---------------------------------------------------------------- 事件
def test_event_rejects_blank_kind_and_name() -> None:
    with pytest.raises(ValueError, match="kind"):
        UsageEvent(kind="   ", name="n")
    with pytest.raises(ValueError, match="name"):
        UsageEvent(kind="k", name="   ")


def test_event_rejects_negative_tokens() -> None:
    with pytest.raises(ValueError, match="不能为负"):
        UsageEvent(kind="llm", name="m", input_tokens=-1)


def test_event_rejects_bool_as_count() -> None:
    """``True`` 是 ``int`` 的子类，直接放行会让计数静默变成 1。"""
    with pytest.raises(ValueError, match="必须是整数"):
        UsageEvent(kind="llm", name="m", calls=True)  # type: ignore[arg-type]


def test_event_labels_are_frozen() -> None:
    labels = {"env": "prod"}
    event = UsageEvent(kind="llm", name="m", labels=labels)
    labels["env"] = "dev"  # 改原始 dict

    assert event.labels["env"] == "prod"


def test_event_total_tokens_and_key() -> None:
    event = UsageEvent(kind="llm", name="m", input_tokens=3, output_tokens=4, tenant="t1")

    assert event.total_tokens == 7
    assert event.key == ("llm", "m", "", "t1", "")


def test_failed_event_counts_failures_by_calls() -> None:
    event = UsageEvent(kind="tool", name="x", calls=3, ok=False)

    assert event.as_total().failures == 3


# ---------------------------------------------------------------- 汇总
def test_total_is_addable() -> None:
    a = UsageTotal(input_tokens=1, output_tokens=2, calls=1, duration=0.5, failures=0)
    b = UsageTotal(input_tokens=10, output_tokens=20, calls=2, duration=1.5, failures=1)

    combined = a + b

    assert combined.total_tokens == 33
    assert combined.calls == 3
    assert combined.duration == 2.0
    assert combined.failures == 1
    assert combined.succeeded == 2


def test_total_is_zero_by_default() -> None:
    assert UsageTotal().is_zero() is True
    assert UsageTotal(calls=1).is_zero() is False


# ---------------------------------------------------------------- 配额
def test_quota_rejects_all_none() -> None:
    """三项全空等于不限额——那就不该传 Quota，传了说明调用方以为有限制。"""
    with pytest.raises(ValueError, match="没有意义"):
        Quota()


def test_quota_rejects_negative_limit() -> None:
    with pytest.raises(ValueError, match="不能为负"):
        Quota(max_tokens=-1)


def test_quota_exactly_at_limit_is_not_exceeded() -> None:
    """用满不算超——这是配额的常识，写成 ``>=`` 会让用户永远用不满额度。"""
    quota = Quota(max_tokens=100)

    assert quota.exceeded_by(UsageTotal(input_tokens=100)) is None
    assert quota.exceeded_by(UsageTotal(input_tokens=101)) is not None


def test_quota_checks_calls_and_duration_too() -> None:
    assert Quota(max_calls=2).exceeded_by(UsageTotal(calls=3)) is not None
    assert Quota(max_duration=1.0).exceeded_by(UsageTotal(duration=1.5)) is not None
    assert Quota(max_calls=2).exceeded_by(UsageTotal(calls=2)) is None


def test_quota_would_exceed_projects_the_next_call() -> None:
    quota = Quota(max_tokens=100)
    current = UsageTotal(input_tokens=90)

    assert quota.would_exceed(current, tokens=5) is None
    assert quota.would_exceed(current, tokens=20) is not None


# ---------------------------------------------------------------- 记录与聚合
def test_record_accumulates_by_key() -> None:
    meter = Meter()
    meter.record_usage("llm", "gpt", input_tokens=10, output_tokens=5)
    meter.record_usage("llm", "gpt", input_tokens=1, output_tokens=2)

    total = meter.totals()

    assert total.total_tokens == 18
    assert total.calls == 2


def test_dimensions_are_isolated() -> None:
    """租户 A 的用量绝不能算进租户 B。"""
    meter = Meter()
    meter.record_usage("llm", "gpt", input_tokens=100, tenant="a")
    meter.record_usage("llm", "gpt", input_tokens=7, tenant="b")

    assert meter.totals(tenant="a").total_tokens == 100
    assert meter.totals(tenant="b").total_tokens == 7
    assert meter.totals().total_tokens == 107


def test_totals_filters_compose() -> None:
    meter = Meter()
    meter.record_usage("llm", "gpt", input_tokens=1, tenant="a", user="u1")
    meter.record_usage("llm", "gpt", input_tokens=2, tenant="a", user="u2")
    meter.record_usage("tool", "search", calls=1, tenant="a", user="u1")

    assert meter.totals(kind="llm", tenant="a").total_tokens == 3
    assert meter.totals(kind="tool").calls == 1
    assert meter.totals(user="u1").calls == 2
    assert meter.totals(name="search").calls == 1


def test_entries_are_sorted_and_complete() -> None:
    meter = Meter()
    meter.record_usage("tool", "b", calls=1)
    meter.record_usage("llm", "a", calls=2)

    entries = meter.entries()

    assert [(e.kind, e.name) for e in entries] == [("llm", "a"), ("tool", "b")]
    assert entries[0].total.calls == 2


def test_keys_lists_aggregation_buckets() -> None:
    meter = Meter()
    meter.record_usage("llm", "gpt", input_tokens=1)
    meter.record_usage("llm", "claude", input_tokens=1)

    assert meter.keys() == (("llm", "claude", "", "", ""), ("llm", "gpt", "", "", ""))


# ---------------------------------------------------------------- 明细
def test_history_is_empty_when_detail_disabled() -> None:
    """默认不留明细：长跑进程里全量事件迟早把内存吃光。"""
    meter = Meter()
    meter.record_usage("llm", "gpt", input_tokens=1)

    assert meter.history() == ()
    assert meter.totals().total_tokens == 1  # 聚合仍然有


def test_history_keeps_events_when_enabled() -> None:
    meter = Meter(max_events=10)
    meter.record_usage("llm", "gpt", input_tokens=1)
    meter.record_usage("llm", "gpt", input_tokens=2)

    assert [e.input_tokens for e in meter.history()] == [1, 2]


def test_history_is_a_ring_buffer() -> None:
    meter = Meter(max_events=2)
    for tokens in (1, 2, 3):
        meter.record_usage("llm", "gpt", input_tokens=tokens)

    assert [e.input_tokens for e in meter.history()] == [2, 3]
    assert meter.totals().total_tokens == 6  # 聚合不受明细窗口影响


def test_negative_max_events_rejected() -> None:
    with pytest.raises(ValueError, match="max_events"):
        Meter(max_events=-1)


# ---------------------------------------------------------------- 计时
def test_timed_records_success() -> None:
    tick = [0.0]
    meter = Meter(clock=lambda: tick[0])

    with meter.timed("tool", "search", tenant="a"):
        tick[0] = 1.25

    total = meter.totals(kind="tool", name="search")
    assert total.calls == 1
    assert total.duration == 1.25
    assert total.failures == 0


def test_timed_records_failure_and_reraises() -> None:
    """失败的调用也要记——只统计成功的，会把「重试很多次才成」的成本算少。"""
    tick = [0.0]
    meter = Meter(clock=lambda: tick[0])

    with pytest.raises(RuntimeError):
        with meter.timed("tool", "boom"):
            tick[0] = 0.5
            raise RuntimeError("挂了")

    total = meter.totals(kind="tool", name="boom")
    assert total.failures == 1
    assert total.duration == 0.5


# ---------------------------------------------------------------- 落库
class FakeRecorder:
    def __init__(self, *, fail: bool = False) -> None:
        self.events: list[UsageEvent] = []
        self.fail = fail

    def write(self, event: UsageEvent) -> None:
        if self.fail:
            raise RuntimeError("计费系统连不上")
        self.events.append(event)


def test_recorder_receives_every_event() -> None:
    recorder = FakeRecorder()
    meter = Meter(recorder=recorder)

    meter.record_usage("llm", "gpt", input_tokens=3)

    assert len(recorder.events) == 1
    assert recorder.events[0].input_tokens == 3


def test_recorder_failure_does_not_break_the_call() -> None:
    """计费系统抖动不应该让一次正常对话失败。"""
    meter = Meter(recorder=FakeRecorder(fail=True))

    meter.record_usage("llm", "gpt", input_tokens=3)

    assert meter.totals().total_tokens == 3  # 内存聚合仍然生效
    assert meter.dropped == 1


def test_recorder_failure_is_observable_via_callback() -> None:
    """不抛但要能被发现——静默丢计量数据在计费场景是事故。"""
    seen: list[tuple[UsageEvent, Exception]] = []
    meter = Meter(
        recorder=FakeRecorder(fail=True),
        on_error=lambda event, exc: seen.append((event, exc)),
    )

    meter.record_usage("llm", "gpt", input_tokens=1)

    assert len(seen) == 1
    assert isinstance(seen[0][1], RuntimeError)


def test_reset_clears_usage_but_not_dropped() -> None:
    """``dropped`` 是故障计数，重置应该清空用量，但不能把故障证据一起抹掉。"""
    meter = Meter(recorder=FakeRecorder(fail=True))
    meter.record_usage("llm", "gpt", input_tokens=1)
    meter.record_usage("llm", "gpt", input_tokens=1)

    meter.reset()

    assert meter.totals().is_zero() is True
    assert meter.dropped == 2


# ---------------------------------------------------------------- 配额判定
def test_check_raises_with_quota_and_total_attached() -> None:
    meter = Meter()
    meter.record_usage("llm", "gpt", input_tokens=50, output_tokens=60)

    with pytest.raises(QuotaExceededError) as info:
        meter.check(Quota(max_tokens=100))

    assert info.value.total.total_tokens == 110
    assert info.value.quota.max_tokens == 100
    assert "110" in str(info.value) and "100" in str(info.value)
    assert info.value.as_dict()["total"]["total_tokens"] == 110


def test_check_scopes_to_dimension() -> None:
    """按租户判定：A 超了不影响 B。"""
    meter = Meter()
    meter.record_usage("llm", "gpt", input_tokens=200, tenant="a")
    meter.record_usage("llm", "gpt", input_tokens=10, tenant="b")

    with pytest.raises(QuotaExceededError):
        meter.check(Quota(max_tokens=100), tenant="a")

    assert meter.check(Quota(max_tokens=100), tenant="b").total_tokens == 10


def test_would_exceed_never_raises() -> None:
    meter = Meter()
    meter.record_usage("llm", "gpt", input_tokens=95)

    assert meter.would_exceed(Quota(max_tokens=100), tokens=1) is None
    assert meter.would_exceed(Quota(max_tokens=100), tokens=10) is not None


def test_metering_error_hierarchy() -> None:
    assert issubclass(QuotaExceededError, MeteringError)
    assert ErrorsModuleExport is MeteringError


# ---------------------------------------------------------------- 并发
def test_concurrent_records_do_not_lose_counts() -> None:
    """计量器会被多个请求线程同时写，丢计数就是计费错误。"""
    meter = Meter()
    threads = 8
    per_thread = 200

    def worker() -> None:
        for _ in range(per_thread):
            meter.record_usage("llm", "gpt", input_tokens=1)

    workers = [threading.Thread(target=worker) for _ in range(threads)]
    for thread in workers:
        thread.start()
    for thread in workers:
        thread.join()

    total = meter.totals()
    assert total.calls == threads * per_thread
    assert total.input_tokens == threads * per_thread
