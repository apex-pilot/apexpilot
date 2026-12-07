"""指标聚合与钩子（Q-24）的契约。

守四件事，任何一件破了就失去「上收」的意义：

* **未设钩子 = 零开销且不记账**（否则嵌入式形态被静默拖重）；
* 钩子抛异常**不影响业务**，只累加 ``dropped``；
* 标签基数**有上限**（label explosion 会把宿主 TSDB 打爆）；
* 聚合器是**实例级**（两个 app 实例互不串，QA-2）。
"""

from __future__ import annotations

import pytest

from apexpilot.kernel.metrics import (
    API_LATENCY,
    LLM_TOKENS,
    METRIC_NAMES,
    WS_CONNECTIONS,
    MetricSample,
    MetricsRegistry,
)


class _Clock:
    """可控时钟：timer 的耗时必须可断言，不能靠 sleep。"""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_hook_disabled_means_no_bookkeeping_at_all() -> None:
    """未设钩子时连聚合字典都不建——这是零开销的实现方式。"""
    samples: list[MetricSample] = []
    metrics = MetricsRegistry()
    assert metrics.enabled is False

    metrics.counter(LLM_TOKENS, 100, route="smart")
    metrics.gauge(WS_CONNECTIONS, 3)
    with metrics.timer(API_LATENCY, route="/chat"):
        pass

    assert metrics.snapshot() == ()
    assert metrics.dropped == 0
    assert samples == []  # 没有钩子，自然也没有样本


def test_counter_sums_and_gauge_keeps_last_value() -> None:
    seen: list[MetricSample] = []
    metrics = MetricsRegistry(hook=seen.append)

    metrics.counter(LLM_TOKENS, 10, route="smart", kind="in")
    metrics.counter(LLM_TOKENS, 5, route="smart", kind="in")
    metrics.gauge(WS_CONNECTIONS, 3, transport="sse")
    metrics.gauge(WS_CONNECTIONS, 7, transport="sse")

    snapshot = {(sample.name, sample.labels): sample for sample in metrics.snapshot()}
    tokens = snapshot[(LLM_TOKENS, (("kind", "in"), ("route", "smart")))]
    assert tokens.value == 15  # counter 求和
    ws = snapshot[(WS_CONNECTIONS, (("transport", "sse"),))]
    assert ws.value == 7  # gauge 取最后值
    assert len(seen) == 4  # 每次写入都推给钩子


def test_gauge_inc_and_dec() -> None:
    metrics = MetricsRegistry(hook=lambda sample: None)
    metrics.inc(WS_CONNECTIONS, transport="ws")
    metrics.inc(WS_CONNECTIONS, transport="ws")
    metrics.dec(WS_CONNECTIONS, transport="ws")

    (sample,) = metrics.snapshot()
    assert sample.value == 1


def test_timer_records_outcome_and_reraises() -> None:
    clock = _Clock()
    samples: list[MetricSample] = []
    metrics = MetricsRegistry(hook=samples.append, clock=clock)

    with pytest.raises(RuntimeError):
        with metrics.timer(API_LATENCY, route="/chat"):
            clock.now = 0.25
            raise RuntimeError("boom")

    (sample,) = samples
    assert sample.value == pytest.approx(0.25)
    assert dict(sample.labels)["outcome"] == "error"


def test_hook_failure_is_swallowed_and_counted() -> None:
    def broken_hook(sample: MetricSample) -> None:
        raise RuntimeError("sink 挂了")

    metrics = MetricsRegistry(hook=broken_hook)
    metrics.counter(LLM_TOKENS, 1)  # 不能抛
    metrics.counter(LLM_TOKENS, 1)

    assert metrics.dropped == 2
    # 聚合本身仍然完成（钩子坏了不该让面板也瞎）
    (sample,) = metrics.snapshot()
    assert sample.value == 2


def test_label_cardinality_is_capped_into_other() -> None:
    metrics = MetricsRegistry(hook=lambda sample: None, max_label_values=2)
    for index in range(5):
        metrics.counter(LLM_TOKENS, 1, route=f"r{index}")

    labels = {dict(sample.labels)["route"] for sample in metrics.snapshot()}
    assert labels == {"r0", "r1", "other"}


def test_two_registries_do_not_share_state() -> None:
    """一进程多实例：指标绝不能串（QA-2 的同一条约束）。"""
    left = MetricsRegistry(hook=lambda sample: None)
    right = MetricsRegistry(hook=lambda sample: None)

    left.counter(LLM_TOKENS, 10)
    right.counter(LLM_TOKENS, 1)

    (left_sample,) = left.snapshot()
    (right_sample,) = right.snapshot()
    assert left_sample.value == 10
    assert right_sample.value == 1


def test_sample_rate_zero_is_rejected_but_partial_rate_is_allowed() -> None:
    with pytest.raises(ValueError):
        MetricsRegistry(sample_rate=0)

    # sample_rate=0.0 会静默丢样本，对计数器是灾难；部分采样是允许的
    metrics = MetricsRegistry(hook=lambda sample: None, sample_rate=0.5, rand=lambda: 0.9)
    metrics.counter(LLM_TOKENS, 1)
    assert metrics.snapshot() == ()

    metrics = MetricsRegistry(hook=lambda sample: None, sample_rate=0.5, rand=lambda: 0.1)
    metrics.counter(LLM_TOKENS, 1)
    assert metrics.snapshot() != ()


def test_standard_metric_names_are_declared_with_kind() -> None:
    """标准名表是「两套命名」的唯一防线，新增指标必须先登记。"""
    assert METRIC_NAMES[API_LATENCY] == "timer"
    assert METRIC_NAMES[LLM_TOKENS] == "counter"
    assert METRIC_NAMES[WS_CONNECTIONS] == "gauge"
    assert len(METRIC_NAMES) == 11


def test_hook_can_be_detached() -> None:
    samples: list[MetricSample] = []
    metrics = MetricsRegistry(hook=samples.append)
    metrics.counter(LLM_TOKENS, 1)
    metrics.set_hook(None)
    metrics.counter(LLM_TOKENS, 1)

    assert len(samples) == 1
    assert metrics.enabled is False
