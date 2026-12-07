"""检查点与待审批记录的数据模型。

两张表的职责必须分开（裁决 Q-10）：

- **checkpoint**：图跑到哪了 —— 长期保留，可按版本回放
- **pending interrupt**：谁在等谁批 —— 生命周期短，按状态清理

把待审批塞进 checkpoint 会丢掉三样东西：跨线程的「待办列表」视图、独立的清理
策略、行级原子抢批。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping

__all__ = (
    "InterruptStatus",
    "Checkpoint",
    "PendingInterrupt",
    "new_approval_id",
    "utc_now",
)


def utc_now() -> str:
    """统一的时间戳格式：UTC + ISO8601，可直接排序和入库。"""
    return datetime.now(timezone.utc).isoformat()


def new_approval_id() -> str:
    """生成审批 ID。不可预测不是安全要求，但顺手用 uuid 免去碰撞担心。"""
    return f"ap_{uuid.uuid4().hex[:16]}"


class InterruptStatus(str, Enum):
    """审批五态，与 Q-08b 裁决的状态机是同一套。

    ``PENDING`` 之外全部是终态：终态不能再改，也不能重复 resolve。
    """

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return self is not InterruptStatus.PENDING


def _require_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 必须是非空字符串，当前为 {value!r}")
    return value.strip()


@dataclass(frozen=True)
class Checkpoint:
    """一次执行快照。

    ``stack`` 是执行栈（外层 → 内层），每层形如
    ``{"graph_id": ..., "node_id": ..., "path": [...]}``。嵌套图的恢复就靠它。
    """

    thread_id: str
    version: int
    stack: tuple[Mapping[str, Any], ...]
    state: Mapping[str, Any]
    created_at: str = field(default_factory=utc_now)
    #: 与本次状态对应的最后一条事件 offset。恢复时据此决定「从哪条事件之后继续补推」。
    #: ``-1`` 表示这次执行没有接入事件流（或早于事件流能力的旧数据）。
    event_offset: int = -1

    def __post_init__(self) -> None:
        object.__setattr__(self, "thread_id", _require_text(self.thread_id, "thread_id"))
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 1:
            raise ValueError(f"version 必须是正整数，当前为 {self.version!r}")
        if (
            not isinstance(self.event_offset, int)
            or isinstance(self.event_offset, bool)
            or self.event_offset < -1
        ):
            raise ValueError(f"event_offset 必须是 >= -1 的整数，当前为 {self.event_offset!r}")
        object.__setattr__(self, "stack", tuple(self.stack))
        if not self.stack:
            raise ValueError("stack 不能为空——空栈意味着没有可恢复的位置")
        object.__setattr__(self, "state", dict(self.state))

    @property
    def interrupt_node(self) -> str:
        """栈顶节点 id —— 恢复时从这里重跑。"""
        return str(self.stack[-1]["node_id"])

    def to_dict(self) -> dict[str, Any]:
        return {
            "thread_id": self.thread_id,
            "version": self.version,
            "stack": [dict(frame) for frame in self.stack],
            "state": dict(self.state),
            "created_at": self.created_at,
            "event_offset": self.event_offset,
        }


@dataclass(frozen=True)
class PendingInterrupt:
    """一条待审批记录。

    ``checkpoint_version`` 是 **fencing token**：恢复时必须与 checkpoint 的版本
    一致，否则说明状态已经被推进，这条审批已作废。
    """

    approval_id: str
    thread_id: str
    checkpoint_version: int
    node_id: str
    request: str = ""
    payload: Mapping[str, Any] = field(default_factory=dict)
    status: InterruptStatus = InterruptStatus.PENDING
    deadline: str | None = None
    assigned_to: str | None = None
    resolved_at: str | None = None
    resolved_by: str | None = None
    reason: str = ""
    resumed_at: str | None = None
    """
    这条审批被**消费**的时间。

    与 ``resolved_at`` 是两件事：``resolved_at`` 是「人做了决定」，``resumed_at``
    是「这个决定被执行了」。批准不等于执行——同一个批准只能执行一次，
    否则副作用会重复。设置它也叫「认领」，用条件更新完成，两个执行者抢同一条
    审批时只有一个能成功。
    """

    def __post_init__(self) -> None:
        object.__setattr__(self, "approval_id", _require_text(self.approval_id, "approval_id"))
        object.__setattr__(self, "thread_id", _require_text(self.thread_id, "thread_id"))
        object.__setattr__(self, "node_id", _require_text(self.node_id, "node_id"))
        if (
            not isinstance(self.checkpoint_version, int)
            or isinstance(self.checkpoint_version, bool)
            or self.checkpoint_version < 1
        ):
            raise ValueError(f"checkpoint_version 必须是正整数，当前为 {self.checkpoint_version!r}")
        object.__setattr__(self, "payload", dict(self.payload))
        if not isinstance(self.status, InterruptStatus):
            object.__setattr__(self, "status", InterruptStatus(self.status))

    @property
    def is_terminal(self) -> bool:
        return self.status.is_terminal

    @property
    def is_consumed(self) -> bool:
        """审批是否已被某个执行者消费。"""
        return self.resumed_at is not None

    def consumed(self, *, at: str | None = None) -> PendingInterrupt:
        """返回「已消费」后的新记录（不改自身，便于存储层原子替换）。"""
        if self.is_consumed:
            raise ValueError(f"审批 {self.approval_id!r} 已在 {self.resumed_at} 被消费")
        return replace(self, resumed_at=at or utc_now())

    def resolved(self, status: InterruptStatus, *, by: str, reason: str = "") -> PendingInterrupt:
        """返回状态跃迁后的新记录（不改自身，便于存储层原子替换）。"""
        if self.is_terminal:
            raise ValueError(f"审批 {self.approval_id!r} 已是终态 {self.status.value}，不能再改")
        if status is InterruptStatus.PENDING:
            raise ValueError("不能用 resolved() 把状态设回 pending")
        return replace(
            self,
            status=status,
            resolved_at=utc_now(),
            resolved_by=by,
            reason=reason,
        )
