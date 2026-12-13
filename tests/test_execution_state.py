"""执行状态机（kernel.execution_state）的迁移表与终态语义。"""

from __future__ import annotations

import pytest

from apexpilot.kernel.execution_state import (
    TERMINAL_EXECUTION_STATES,
    TERMINAL_NODE_STATES,
    ExecutionState,
    NodeState,
    is_terminal_execution_state,
    is_terminal_node_state,
    validate_execution_transition,
    validate_node_transition,
)


@pytest.mark.parametrize(
    "from_state,to_state",
    [
        (ExecutionState.CREATED, ExecutionState.QUEUED),
        (ExecutionState.CREATED, ExecutionState.WAITING),
        (ExecutionState.QUEUED, ExecutionState.RUNNING),
        (ExecutionState.QUEUED, ExecutionState.SUCCEEDED),  # 队列消费者直接跑完
        (ExecutionState.RUNNING, ExecutionState.RETRYING),
        (ExecutionState.WAITING, ExecutionState.QUEUED),   # 等待结束重新入队
        (ExecutionState.FAILED, ExecutionState.RETRYING),  # 手动重跑
        (ExecutionState.CANCELLED, ExecutionState.RETRYING),
    ],
)
def test_legal_execution_transitions(from_state, to_state) -> None:
    assert validate_execution_transition(from_state.value, to_state.value)


@pytest.mark.parametrize(
    "from_state,to_state",
    [
        (ExecutionState.CREATED, ExecutionState.SUCCEEDED),   # 没跑就成功
        (ExecutionState.CREATED, ExecutionState.FAILED),
        (ExecutionState.SUCCEEDED, ExecutionState.RUNNING),   # 复活必须经 RETRYING
        (ExecutionState.TIMEOUT, ExecutionState.RETRYING),    # 超时是封闭终态
        (ExecutionState.PAUSED, ExecutionState.SUCCEEDED),
    ],
)
def test_illegal_execution_transitions(from_state, to_state) -> None:
    assert not validate_execution_transition(from_state.value, to_state.value)


def test_same_state_is_idempotent() -> None:
    assert validate_execution_transition("RUNNING", "RUNNING")
    assert validate_node_transition("RUNNING", "RUNNING")


def test_node_transitions() -> None:
    assert validate_node_transition(NodeState.PENDING.value, NodeState.SKIPPED.value)
    assert validate_node_transition(NodeState.RUNNING.value, NodeState.SUCCESS.value)
    assert validate_node_transition(NodeState.WAITING.value, NodeState.RUNNING.value)
    assert not validate_node_transition(NodeState.SUCCESS.value, NodeState.RUNNING.value)
    assert not validate_node_transition(NodeState.SKIPPED.value, NodeState.RUNNING.value)


def test_terminal_sets() -> None:
    assert TERMINAL_EXECUTION_STATES == {"SUCCEEDED", "FAILED", "CANCELLED", "TIMEOUT"}
    assert is_terminal_execution_state("TIMEOUT")
    assert not is_terminal_execution_state("RETRYING")
    assert TERMINAL_NODE_STATES == {"SUCCESS", "FAILED", "SKIPPED", "CANCELLED", "STUB"}
    assert is_terminal_node_state("STUB")
    assert not is_terminal_node_state("WAITING")
