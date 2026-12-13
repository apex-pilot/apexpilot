"""子 Agent 派生守卫（agentkit.spawn_guard）的准入判定。

守的是两件事：**无限递归被挡住**、**配额正好用满时不再放行**（准入语义用 ``exhausted``，
额度用完即挡，而不是等超了才拦）。
"""

from __future__ import annotations

import pytest

from apexpilot.agentkit.spawn_guard import (
    SpawnLimitError,
    SpawnLimits,
    SpawnRegistry,
    SpawnState,
    limit_of,
    root_key_for,
)


def test_inherited_takes_tighter_constraints() -> None:
    child = SpawnLimits(max_depth=1, max_children=20, max_concurrency=2)
    parent = SpawnLimits(max_depth=3, max_children=10, max_concurrency=4, deadline_ts=100.0)
    inherited = child.inherited(parent)
    assert inherited.max_depth == 1      # 子更紧
    assert inherited.max_children == 10  # 父更紧
    assert inherited.max_concurrency == 2
    assert inherited.deadline_ts == 100.0


def test_depth_limit_blocks_before_spawning() -> None:
    state = SpawnState(root_key="k", limits=SpawnLimits(max_depth=2))
    state.acquire(depth=1)
    with pytest.raises(SpawnLimitError) as info:
        state.acquire(depth=2)          # 已达上限，再深一层要挡
    assert info.value.limit == "max_depth"


def test_children_limit_exhausts_at_exact_quota() -> None:
    state = SpawnState(root_key="k", limits=SpawnLimits(max_children=2))
    state.acquire(depth=1)
    state.acquire(depth=1)
    assert state.children_total == 2
    with pytest.raises(SpawnLimitError) as info:
        state.acquire(depth=1)          # 额度正好用满就该挡（准入语义）
    assert info.value.limit == "max_children"


def test_concurrency_waits_then_proceeds_after_release() -> None:
    state = SpawnState(root_key="k", limits=SpawnLimits(max_concurrency=1))
    state.acquire(depth=1)
    assert state.active == 1
    state.release()
    state.acquire(depth=1)              # 槽位释放后可以再开
    assert state.active == 1


def test_token_and_tool_quota() -> None:
    state = SpawnState(root_key="k", limits=SpawnLimits(max_tokens=100, max_tool_calls=1))
    state.record_usage(tokens=100)
    with pytest.raises(SpawnLimitError) as info:
        state.acquire(depth=1)
    assert info.value.limit == "max_tokens"

    other = SpawnState(root_key="k2", limits=SpawnLimits(max_tool_calls=1))
    other.record_usage(tool_calls=1)
    with pytest.raises(SpawnLimitError) as info2:
        other.acquire(depth=1)
    assert info2.value.limit == "max_tool_calls"


def test_deadline_in_the_past_blocks_immediately() -> None:
    state = SpawnState(root_key="k", limits=SpawnLimits(deadline_ts=1.0))
    with pytest.raises(SpawnLimitError) as info:
        state.acquire(depth=1)
    assert info.value.limit == "deadline"


def test_registry_requires_explicit_limits_on_first_create() -> None:
    registry = SpawnRegistry()
    with pytest.raises(ValueError, match="limits 不能为空"):
        registry.get_or_create("root")   # SDK 不知道宿主的限额来源
    state = registry.get_or_create("root", limits=SpawnLimits(max_children=1))
    assert registry.get("root") is state
    registry.discard("root")
    assert registry.get("root") is None


def test_usage_counters_are_visible() -> None:
    state = SpawnState(root_key="k", limits=SpawnLimits(max_cost=1.0))
    state.record_usage(tokens=7, cost=0.25, tool_calls=2)
    assert state.tokens_used == 7
    assert state.cost_used == pytest.approx(0.25)
    assert state.tool_calls_used == 2


def test_root_key_prefers_root_id_then_thread_id() -> None:
    assert root_key_for("session-1") == "session-1"
    assert root_key_for({"configurable": {"thread_id": "t1"}}) == "t1"
    assert root_key_for({"configurable": {"_spawn_root_key": "r1", "thread_id": "t1"}}) == "r1"
    assert root_key_for(None) == "global"


def test_limit_of_maps_reason_prefix() -> None:
    assert limit_of("children 超限 (16/16)") == "max_children"
    assert limit_of("token 已用尽") == "max_tokens"
    assert limit_of("未知理由") == ""
