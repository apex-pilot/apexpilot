"""成本模型的语义测试（``kernel/metering/cost.py``）。

盯四件事：三类成本的算术关系、纯公式不带价表、聚合按 ``calls`` 而不是记录条数累加、
未知维度直接报错（静默返回空会让调用方以为「没有开销」）。
"""

from __future__ import annotations

import pytest

from apexpilot.kernel.metering import (
    AGGREGATION_DIMENSIONS,
    CostBreakdown,
    UsageAggregator,
    UsageRecord,
    cost_of_tokens,
)


def test_cost_of_tokens_is_tokens_per_thousand() -> None:
    """单价按 USD/1K 计：1000 prompt + 1000 completion 正好是两价之和。"""
    assert cost_of_tokens(1000, 1000, 0.00014, 0.00028) == pytest.approx(0.00042)


def test_cost_of_tokens_keeps_six_decimals() -> None:
    """单次成本常在 1e-4 量级：4 位小数会把小模型的开销抹平成 0。"""
    assert cost_of_tokens(1, 0, 0.00014, 0.0) == 0.000000


def test_cost_breakdown_relationships() -> None:
    cost = CostBreakdown(provider_cost=1.0, platform_cost=0.2, user_price=1.5)
    assert cost.total == pytest.approx(1.2)
    assert cost.margin == pytest.approx(0.3)
    assert cost.to_dict()["margin"] == pytest.approx(0.3)


def test_cost_breakdown_roundtrips() -> None:
    cost = CostBreakdown(provider_cost=0.5, platform_cost=0.1, user_price=0.9)
    back = CostBreakdown.from_dict(cost.to_dict())
    assert (back.provider_cost, back.platform_cost, back.user_price) == (0.5, 0.1, 0.9)


def test_record_roundtrips_through_dict() -> None:
    record = UsageRecord(
        user="u1",
        agent="a1",
        model="deepseek-chat",
        tokens={"prompt": 100, "completion": 50},
        calls=2,
        cost=CostBreakdown(provider_cost=0.001),
    )
    back = UsageRecord.from_dict(record.to_dict())
    assert back.total_tokens == 150
    assert back.calls == 2
    assert back.cost.provider_cost == pytest.approx(0.001)


def test_aggregator_counts_calls_not_rows() -> None:
    """明细行会把多次重试合并成一行：把行数当调用次数会低估调用量。"""
    aggregator = UsageAggregator()
    aggregator.record(UsageRecord(model="m1", tokens={"prompt": 10}, calls=3))
    aggregator.record(UsageRecord(model="m1", tokens={"prompt": 20}, calls=1))

    row = aggregator.top("model", n=1)[0]
    assert row["calls"] == 4
    assert row["tokens"] == 30


def test_aggregator_orders_by_total_cost() -> None:
    aggregator = UsageAggregator()
    aggregator.record(UsageRecord(model="cheap", cost=CostBreakdown(provider_cost=0.01)))
    aggregator.record(
        UsageRecord(model="pricey", cost=CostBreakdown(provider_cost=0.5, platform_cost=0.5))
    )

    rows = aggregator.top("model")
    assert [row["key"] for row in rows] == ["pricey", "cheap"]


def test_aggregator_rejects_unknown_dimension() -> None:
    aggregator = UsageAggregator()
    with pytest.raises(ValueError):
        aggregator.top("color")


def test_totals_split_three_costs() -> None:
    aggregator = UsageAggregator()
    aggregator.record(
        UsageRecord(
            calls=2, cost=CostBreakdown(provider_cost=1.0, platform_cost=0.5, user_price=2.0)
        )
    )
    totals = aggregator.totals()

    assert totals["calls"] == 2
    assert totals["provider_cost"] == pytest.approx(1.0)
    assert totals["platform_cost"] == pytest.approx(0.5)
    assert totals["user_price"] == pytest.approx(2.0)
    assert totals["margin"] == pytest.approx(0.5)


def test_aggregation_dimensions_are_record_fields() -> None:
    """维度名必须是记录上的字段，聚合时才能直接 ``getattr``。"""
    for dim in AGGREGATION_DIMENSIONS:
        assert hasattr(UsageRecord(), dim)
