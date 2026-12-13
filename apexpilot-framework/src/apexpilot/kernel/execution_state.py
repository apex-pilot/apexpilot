"""执行过程的状态机：执行级 / 节点级状态、终态集合与迁移校验。

与 :mod:`apexpilot.kernel.execution` 的分工：那个模块描述「一次执行**跑完之后**的结果与
错误」；本模块描述「一次执行**跑的过程中**处在哪个阶段」。两者都只有类型与纯函数，
无模块级状态、无 IO，因此可以放在内核里被任何宿主共用。

## 为什么把状态与迁移表固定下来

状态字符串散在各业务代码里时，会出现两种只有在线上才暴露的问题：

1. **同一个状态两个名字**（``COMPLETED`` / ``SUCCEEDED``），前端按其中一个染色，另一个
   显示成灰色——看起来像「任务没跑完」；
2. **没人知道某次跳转合不合法**（``FAILED`` 直接跳 ``RUNNING`` 而不经过 ``RETRYING``），
   于是「重试」在统计里被算成两次独立执行。

所以这里做三件事：状态取值集中、终态集合集中、迁移表集中，判定走一个纯函数。

## 迁移表的两条约定

- **同状态迁移视为合法**（幂等）：状态没变的重试 / 重复上报不该报错，否则调用方要
  处处加 ``if new != old``。
- **终态的封闭性**：``TIMEOUT`` 是策略终态，不出边；``FAILED`` / ``SUCCEEDED`` /
  ``CANCELLED`` 只能经 ``RETRYING`` 复活（「手动重跑」必须显式经过重试态，否则统计
  里无法区分「新的一次」与「同一个执行复活」）。
"""

from __future__ import annotations

from enum import Enum
from typing import Dict, Final, Set

__all__ = (
    "ExecutionState",
    "NodeState",
    "TERMINAL_EXECUTION_STATES",
    "TERMINAL_NODE_STATES",
    "validate_execution_transition",
    "validate_node_transition",
    "is_terminal_execution_state",
    "is_terminal_node_state",
)


class ExecutionState(str, Enum):
    """执行级状态（一次执行的生命周期）。"""

    CREATED = "CREATED"          # 已创建，未入队
    QUEUED = "QUEUED"            # 已入队，等待执行
    RUNNING = "RUNNING"          # 执行中
    WAITING = "WAITING"          # 等待外部条件（审批 / 依赖 / 人工输入）
    PAUSED = "PAUSED"            # 暂停（可恢复）
    RETRYING = "RETRYING"        # 重试中（自动 / 手动）
    SUCCEEDED = "SUCCEEDED"      # 成功（终态）
    FAILED = "FAILED"            # 失败（终态）
    CANCELLED = "CANCELLED"      # 已取消（终态）
    TIMEOUT = "TIMEOUT"          # 超时（终态）


class NodeState(str, Enum):
    """节点级状态（一次执行内部某个节点 / 步骤的状态）。"""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    WAITING = "WAITING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    CANCELLED = "CANCELLED"
    #: 未真正实现（占位节点）。单列一个状态而不是复用 SUCCESS：占位被显示成成功，
    #: 是「看起来跑完了其实什么都没做」这类事故的源头。
    STUB = "STUB"


#: 执行级终态集合。
TERMINAL_EXECUTION_STATES: Final[Set[str]] = {
    ExecutionState.SUCCEEDED.value,
    ExecutionState.FAILED.value,
    ExecutionState.CANCELLED.value,
    ExecutionState.TIMEOUT.value,
}

#: 节点级终态集合。
TERMINAL_NODE_STATES: Final[Set[str]] = {
    NodeState.SUCCESS.value,
    NodeState.FAILED.value,
    NodeState.SKIPPED.value,
    NodeState.CANCELLED.value,
    NodeState.STUB.value,
}

#: 执行级允许迁移表（from -> to）。
_ALLOWED_EXECUTION_TRANSITIONS: Dict[str, Set[str]] = {
    ExecutionState.CREATED.value: {
        ExecutionState.QUEUED.value,
        ExecutionState.RUNNING.value,
        ExecutionState.WAITING.value,    # 创建即进入等待（依赖未满足 / 待审批）
        ExecutionState.CANCELLED.value,
    },
    ExecutionState.QUEUED.value: {
        ExecutionState.RUNNING.value,
        ExecutionState.WAITING.value,    # 入队后再挂起（等待审批）
        ExecutionState.SUCCEEDED.value,  # 队列消费者直接跑完，不经 RUNNING
        ExecutionState.FAILED.value,     # 队列消费者直接失败
        ExecutionState.CANCELLED.value,
        ExecutionState.TIMEOUT.value,
    },
    ExecutionState.RUNNING.value: {
        ExecutionState.WAITING.value,
        ExecutionState.PAUSED.value,
        ExecutionState.RETRYING.value,
        ExecutionState.SUCCEEDED.value,
        ExecutionState.FAILED.value,
        ExecutionState.CANCELLED.value,
        ExecutionState.TIMEOUT.value,
    },
    ExecutionState.WAITING.value: {
        ExecutionState.QUEUED.value,     # 等待结束后重新入队
        ExecutionState.RUNNING.value,
        ExecutionState.PAUSED.value,
        ExecutionState.SUCCEEDED.value,  # 等待条件消失后直接终态（协调器聚合语义）
        ExecutionState.FAILED.value,
        ExecutionState.CANCELLED.value,
        ExecutionState.TIMEOUT.value,
    },
    ExecutionState.PAUSED.value: {
        ExecutionState.RUNNING.value,
        ExecutionState.CANCELLED.value,
        ExecutionState.TIMEOUT.value,
    },
    ExecutionState.RETRYING.value: {
        ExecutionState.QUEUED.value,
        ExecutionState.RUNNING.value,
        ExecutionState.CANCELLED.value,
        ExecutionState.TIMEOUT.value,
    },
    # 终态出口：FAILED / SUCCEEDED / CANCELLED 可经手动重跑（RETRYING）复活；
    # TIMEOUT 视为策略终态，保持封闭（需重跑时走新建流程）。
    ExecutionState.FAILED.value: {ExecutionState.RETRYING.value},
    ExecutionState.SUCCEEDED.value: {ExecutionState.RETRYING.value},
    ExecutionState.CANCELLED.value: {ExecutionState.RETRYING.value},
}

#: 节点级允许迁移表。
_ALLOWED_NODE_TRANSITIONS: Dict[str, Set[str]] = {
    NodeState.PENDING.value: {
        NodeState.RUNNING.value,
        NodeState.SKIPPED.value,
        NodeState.CANCELLED.value,
    },
    NodeState.RUNNING.value: {
        NodeState.WAITING.value,
        NodeState.SUCCESS.value,
        NodeState.FAILED.value,
        NodeState.CANCELLED.value,
        NodeState.SKIPPED.value,
    },
    NodeState.WAITING.value: {
        NodeState.RUNNING.value,
        NodeState.CANCELLED.value,
        NodeState.FAILED.value,
    },
    # 终态不可再迁移
    NodeState.SUCCESS.value: set(),
    NodeState.FAILED.value: set(),
    NodeState.SKIPPED.value: set(),
    NodeState.CANCELLED.value: set(),
}


def validate_execution_transition(from_state: str, to_state: str) -> bool:
    """校验执行级状态迁移是否合法（同状态视为合法幂等迁移）。"""
    if from_state == to_state:
        return True
    return to_state in _ALLOWED_EXECUTION_TRANSITIONS.get(from_state, set())


def validate_node_transition(from_state: str, to_state: str) -> bool:
    """校验节点级状态迁移是否合法（同状态视为合法幂等迁移）。"""
    if from_state == to_state:
        return True
    return to_state in _ALLOWED_NODE_TRANSITIONS.get(from_state, set())


def is_terminal_execution_state(state: str) -> bool:
    """是否执行级终态。"""
    return state in TERMINAL_EXECUTION_STATES


def is_terminal_node_state(state: str) -> bool:
    """是否节点级终态。"""
    return state in TERMINAL_NODE_STATES
