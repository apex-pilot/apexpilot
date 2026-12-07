"""checkpoint / 审批相关的错误。

分两类：

- **配置/编程错误**（如重复 resolve）—— 调用方用错了 API
- **状态冲突**（如 fencing 校验失败）—— 正常业务里会发生，必须能区分出来处理
"""

from __future__ import annotations

from .models import InterruptStatus

__all__ = (
    "CheckpointError",
    "UnknownApprovalError",
    "UnknownThreadError",
    "AlreadyResolvedError",
    "StaleInterruptError",
    "MissingCheckpointError",
    "CannotResumeError",
)


class CheckpointError(Exception):
    """本包所有错误的基类。"""


class UnknownApprovalError(CheckpointError):
    def __init__(self, approval_id: str) -> None:
        super().__init__(f"审批 {approval_id!r} 不存在")
        self.approval_id = approval_id


class UnknownThreadError(CheckpointError):
    def __init__(self, thread_id: str) -> None:
        super().__init__(f"线程 {thread_id!r} 没有任何检查点")
        self.thread_id = thread_id


class AlreadyResolvedError(CheckpointError):
    """抢批失败：这条审批已经被别人处理过。"""

    def __init__(self, approval_id: str, status: InterruptStatus, by: str | None = None) -> None:
        who = f"（由 {by} 处理）" if by else ""
        super().__init__(f"审批 {approval_id!r} 已是 {status.value} 状态{who}，本次操作未生效")
        self.approval_id = approval_id
        self.status = status


class AlreadyResumedError(CheckpointError):
    """审批已被消费：同一个批准只能执行一次。

    为什么不复用 :class:`AlreadyResolvedError`：那是「人做了两次决定」——
    冲突在审批侧，业务方只需要看到结论。这里是「同一个决定被执行了两次」——
    冲突在执行侧，后果是**副作用重复**（转了两笔账、发了两封邮件），
    调用方必须能分辨这两种情况才能决定是忽略还是告警。
    """

    def __init__(self, approval_id: str, resumed_at: str) -> None:
        self.approval_id = approval_id
        self.resumed_at = resumed_at
        super().__init__(
            f"审批 {approval_id!r} 已在 {resumed_at} 被消费，不能重复恢复执行"
            "——同一个批准只允许执行一次，重复执行会让副作用发生两遍"
        )


class StaleInterruptError(CheckpointError):
    """fencing 校验失败：审批指向的检查点已经不是最新版本。

    这通常意味着「另一个流程把状态推进了」，此时用旧审批恢复会得到错误状态。
    **必须报错，不允许自动选最近的版本**。
    """

    def __init__(self, approval_id: str, wanted: int, actual: int, thread_id: str) -> None:
        super().__init__(
            f"审批 {approval_id!r} 指向线程 {thread_id!r} 的检查点 v{wanted}，"
            f"但当前最新为 v{actual}——状态已被推进，拒绝用旧审批恢复"
        )
        self.approval_id = approval_id
        self.wanted = wanted
        self.actual = actual
        self.thread_id = thread_id


class MissingCheckpointError(CheckpointError):
    def __init__(self, thread_id: str, version: int) -> None:
        super().__init__(f"线程 {thread_id!r} 的检查点 v{version} 不存在（可能已被清理）")
        self.thread_id = thread_id
        self.version = version


class CannotResumeError(CheckpointError):
    def __init__(self, approval_id: str, status: InterruptStatus) -> None:
        super().__init__(
            f"审批 {approval_id!r} 处于 {status.value} 状态，不能用于恢复"
            "（只有 approved 能继续；pending 需先处理，rejected/expired/cancelled 不能恢复）"
        )
        self.approval_id = approval_id
        self.status = status
