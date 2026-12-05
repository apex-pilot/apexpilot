"""检查点与审批的存储：协议、内存实现、恢复编排。

**为什么两套存储要一起提供**：恢复必须同时读「图跑到哪」和「审批到没到」，
任何一方缺失都恢复不了。把它们拆成两套 API 但提供一个组合入口
:func:`plan_resume`，调用方就不用自己拼装顺序和校验。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from .errors import (
    AlreadyResolvedError,
    CannotResumeError,
    CheckpointError,
    MissingCheckpointError,
    StaleInterruptError,
    UnknownApprovalError,
    UnknownThreadError,
)
from .models import Checkpoint, InterruptStatus, PendingInterrupt

__all__ = (
    "CheckpointStore",
    "InterruptStore",
    "MemoryCheckpointStore",
    "MemoryInterruptStore",
    "ResumePlan",
    "plan_resume",
)


# ---------------------------------------------------------------- 协议
@runtime_checkable
class CheckpointStore(Protocol):
    """检查点存储。版本号在同一 ``thread_id`` 内单调递增、不可重复。"""

    def save(self, checkpoint: Checkpoint) -> None:
        """写入一个新版本；版本已存在时报错（不做静默覆盖）。"""

    def load(self, thread_id: str, version: int) -> Checkpoint:
        """按版本取；不存在抛 :class:`MissingCheckpointError`。"""

    def latest(self, thread_id: str) -> Checkpoint:
        """取该线程最新的一个版本；没有抛 :class:`UnknownThreadError`。"""


@runtime_checkable
class InterruptStore(Protocol):
    """审批记录存储。``resolve`` 必须是原子的。"""

    def create(self, record: PendingInterrupt) -> None: ...

    def get(self, approval_id: str) -> PendingInterrupt: ...

    def resolve(
        self,
        approval_id: str,
        status: InterruptStatus,
        *,
        by: str,
        reason: str = "",
    ) -> PendingInterrupt:
        """把 ``pending`` 迁到终态。**已被处理时抛 AlreadyResolvedError**。"""

    def pending(self, thread_id: str | None = None) -> tuple[PendingInterrupt, ...]:
        """跨线程列出待处理——这就是「独立表」换来的那个视图。"""


# ---------------------------------------------------------------- 内存实现
class MemoryCheckpointStore:
    """进程内实现。用于测试与单机模式；生产应换关系库实现。"""

    __slots__ = ("_lock", "_by_thread")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_thread: dict[str, dict[int, Checkpoint]] = {}

    def save(self, checkpoint: Checkpoint) -> None:
        with self._lock:
            versions = self._by_thread.setdefault(checkpoint.thread_id, {})
            if checkpoint.version in versions:
                raise CheckpointError(
                    f"线程 {checkpoint.thread_id!r} 的检查点 v{checkpoint.version} 已存在"
                    "（版本号必须唯一，不能覆盖历史）"
                )
            versions[checkpoint.version] = checkpoint

    def load(self, thread_id: str, version: int) -> Checkpoint:
        with self._lock:
            versions = self._by_thread.get(thread_id) or {}
            found = versions.get(version)
        if found is None:
            raise MissingCheckpointError(thread_id, version)
        return found

    def latest(self, thread_id: str) -> Checkpoint:
        with self._lock:
            versions = self._by_thread.get(thread_id) or {}
            if not versions:
                raise UnknownThreadError(thread_id)
            best = versions[max(versions)]
        return best

    def history(self, thread_id: str) -> tuple[Checkpoint, ...]:
        with self._lock:
            versions = self._by_thread.get(thread_id) or {}
            ordered = tuple(versions[key] for key in sorted(versions))
        return ordered

    def clear(self) -> None:
        with self._lock:
            self._by_thread.clear()


class MemoryInterruptStore:
    """进程内实现。``resolve`` 用锁保证「多人同时批，只有一个成功」。"""

    __slots__ = ("_lock", "_records")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: dict[str, PendingInterrupt] = {}

    def create(self, record: PendingInterrupt) -> None:
        with self._lock:
            if record.approval_id in self._records:
                raise CheckpointError(f"审批 {record.approval_id!r} 已存在，不能重复创建")
            self._records[record.approval_id] = record

    def get(self, approval_id: str) -> PendingInterrupt:
        with self._lock:
            found = self._records.get(approval_id)
        if found is None:
            raise UnknownApprovalError(approval_id)
        return found

    def resolve(
        self,
        approval_id: str,
        status: InterruptStatus,
        *,
        by: str,
        reason: str = "",
    ) -> PendingInterrupt:
        with self._lock:
            current = self._records.get(approval_id)
            if current is None:
                raise UnknownApprovalError(approval_id)
            if current.is_terminal:
                raise AlreadyResolvedError(approval_id, current.status, current.resolved_by)
            updated = current.resolved(status, by=by, reason=reason)
            self._records[approval_id] = updated
        return updated

    def pending(self, thread_id: str | None = None) -> tuple[PendingInterrupt, ...]:
        with self._lock:
            items = [
                record
                for record in self._records.values()
                if record.status is InterruptStatus.PENDING
                and (thread_id is None or record.thread_id == thread_id)
            ]
        return tuple(sorted(items, key=lambda record: (record.thread_id, record.approval_id)))

    def all_records(self) -> tuple[PendingInterrupt, ...]:
        """含终态的全量视图，用于审计与调试。"""
        with self._lock:
            return tuple(self._records.values())

    def clear(self) -> None:
        with self._lock:
            self._records.clear()


# ---------------------------------------------------------------- 恢复编排
@dataclass(frozen=True)
class ResumePlan:
    """一次恢复所需要的一切：检查点 + 触发它的那条审批。"""

    checkpoint: Checkpoint
    interrupt: PendingInterrupt

    @property
    def thread_id(self) -> str:
        return self.checkpoint.thread_id

    @property
    def payload(self) -> dict:
        """审批侧的载荷（审批人填的补充信息）。"""
        return dict(self.interrupt.payload)


def plan_resume(
    checkpoints: CheckpointStore,
    interrupts: InterruptStore,
    approval_id: str,
    *,
    allowed: tuple[InterruptStatus, ...] = (InterruptStatus.APPROVED,),
) -> ResumePlan:
    """校验并组装恢复所需的材料。

    三条校验，每条都对应一种真实的失败：

    1. 审批状态必须在 ``allowed`` 里。默认只认 ``approved``——``pending`` 还没批、
       ``rejected`` 明确否决。驳回后要重跑节点（``on_reject=retry``）时，调用方
       显式把 ``REJECTED`` 也加进来；不放进默认值，是为了让「驳回也能继续执行」
       这个决定在调用处可见，而不是悄悄生效
    2. 审批指向的检查点必须存在——可能被清理策略删了
    3. **该检查点必须仍是最新版本**（fencing）——否则状态已被推进，用旧审批恢复
       会得到错误状态
    """
    record = interrupts.get(approval_id)
    if record.status not in allowed:
        raise CannotResumeError(approval_id, record.status)

    checkpoint = checkpoints.load(record.thread_id, record.checkpoint_version)
    latest = checkpoints.latest(record.thread_id)
    if latest.version != checkpoint.version:
        raise StaleInterruptError(approval_id, checkpoint.version, latest.version, record.thread_id)
    return ResumePlan(checkpoint=checkpoint, interrupt=record)
