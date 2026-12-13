"""``kernel.budget``：上限声明、继承收紧、两个判定入口的边界语义。

重点锁的是 ``exceeded`` 与 ``exhausted`` 那一格之差：事后刹车允许「正好用满」，
准入判定不允许——两处若混用，现象是「额度还剩 1 却调不动」或「多花一次」。
"""

from __future__ import annotations

import time

import pytest

from apexpilot.kernel.budget import (
    Budget,
    BudgetExceededError,
    BudgetTracker,
    is_under_budget,
)

# ── 声明与继承 ──────────────────────────────────────────────────────────────

def test_unlimited_by_default():
    assert Budget().is_unlimited() is True
    assert Budget(max_tokens=1).is_unlimited() is False


def test_inherited_takes_tighter_side():
    parent = Budget(max_tokens=100, max_cost=1.0, max_depth=3, deadline=1000.0)
    child = Budget(max_tokens=500, max_depth=1, deadline=2000.0).inherited(parent)
    assert child.max_tokens == 100  # 父更紧
    assert child.max_depth == 1  # 子更紧
    assert child.deadline == 1000.0  # 更早的截止
    assert child.max_cost == 1.0  # 子没设 → 用父的


def test_inherited_without_parent_is_identity():
    budget = Budget(max_tokens=7)
    assert budget.inherited(None).max_tokens == 7


# ── 两个判定入口 ────────────────────────────────────────────────────────────

def test_exceeded_allows_exactly_at_limit():
    tracker = BudgetTracker(budget=Budget(max_tokens=100))
    tracker.add_tokens(100)
    assert tracker.exceeded() is None  # 正好用满：已发生的动作不算超
    tracker.add_tokens(1)
    assert "token" in tracker.exceeded()


def test_exhausted_blocks_at_limit():
    tracker = BudgetTracker(budget=Budget(max_tokens=100))
    assert tracker.exhausted() is None
    tracker.add_tokens(100)
    assert "token" in tracker.exhausted()  # 额度用尽 → 不能再开新动作


def test_exhausted_deadline_is_inclusive():
    tracker = BudgetTracker(budget=Budget(deadline=time.time() - 1))
    assert "deadline" in tracker.exhausted()


def test_counters_block_on_reaching_the_cap():
    """计数器类（轮次/工具调用/子执行）达到上限即挡住下一次。"""
    tools = BudgetTracker(budget=Budget(max_tool_calls=2))
    tools.add_tool_call()
    tools.add_tool_call()
    assert "tool-call" in tools.exhausted()

    children = BudgetTracker(budget=Budget(max_children=1))
    children.add_child()
    assert "children" in children.exhausted()


def test_ensure_room_raises_same_reason():
    tracker = BudgetTracker(budget=Budget(max_cost=0.5))
    tracker.add_cost(0.5)
    with pytest.raises(BudgetExceededError) as ei:
        tracker.ensure_room()
    assert "cost" in str(ei.value)


def test_check_raises_budget_exceeded():
    tracker = BudgetTracker(budget=Budget(max_turns=1))
    tracker.add_turn()
    with pytest.raises(BudgetExceededError):
        tracker.check()


# ── 累计与快照 ──────────────────────────────────────────────────────────────

def test_negative_accumulation_is_clamped():
    tracker = BudgetTracker()
    tracker.add_tokens(-5)
    tracker.add_cost(-1.0)
    assert tracker.tokens_used == 0 and tracker.cost_used == 0.0


def test_track_concurrency_keeps_peak():
    """并发是容量不是预算：峰值不参与准入（满了应该等，不是拒绝）。"""
    tracker = BudgetTracker(budget=Budget(max_concurrency=4))
    tracker.track_concurrency(3)
    tracker.track_concurrency(1)
    assert tracker.concurrency_peak == 3
    tracker.track_concurrency(4)
    assert tracker.exhausted() is None
    assert tracker.exceeded() is None  # 正好用满不算超
    tracker.track_concurrency(5)
    assert "concurrency" in tracker.exceeded()  # 真超了才告警


def test_snapshot_is_serialisable():
    tracker = BudgetTracker(budget=Budget(max_tokens=10))
    tracker.add_tokens(3)
    snap = tracker.snapshot()
    assert snap["tokens_used"] == 3
    assert snap["budget"]["max_tokens"] == 10
    assert is_under_budget(tracker) is True


def test_start_is_idempotent():
    tracker = BudgetTracker()
    tracker.start()
    first = tracker.elapsed_seconds
    tracker.start()
    assert tracker.elapsed_seconds >= first
