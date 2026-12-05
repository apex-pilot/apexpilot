"""审批服务：把票聚合成状态跃迁，并负责超时结算。

两件事刻意不做：

- **不起后台线程定时扫**。嵌入式 SDK 里 import 一下就起守护线程，等于改变了宿主
  进程的行为（违反 kernel 的「import 零副作用」）。改为「读的时候惰性结算」+
  「调用方显式 sweep」。
- **不替调用方决定驳回后怎么走**。它只把状态落成 ``REJECTED``，往哪走交给
  Engine 侧按策略里的 ``on_reject`` 决定——服务层不该知道图长什么样。
"""

from __future__ import annotations

from datetime import datetime

from ..checkpoint import (
    AlreadyResolvedError,
    InterruptStatus,
    InterruptStore,
    PendingInterrupt,
)
from .errors import UnauthorizedApproverError
from .models import (
    ApprovalDecision,
    ApprovalPolicy,
    ApprovalRequest,
    Decision,
    RejectAction,
    TimeoutAction,
    is_expired,
)
from .policy import evaluate
from .stores import ApprovalStore

__all__ = ("ApprovalService", "SYSTEM_TIMEOUT")

#: 超时结算时记的「审批人」。带 ``system:`` 前缀，审计时一眼能分清
#: 「这是到点自动结的」还是「人批的」。
SYSTEM_TIMEOUT = "system:timeout"

_TIMEOUT_TO_STATUS = {
    TimeoutAction.APPROVE: InterruptStatus.APPROVED,
    TimeoutAction.REJECT: InterruptStatus.REJECTED,
    TimeoutAction.EXPIRE: InterruptStatus.EXPIRED,
}


class ApprovalService:
    """审批业务语义的入口。

    ``interrupts`` 提供状态机，``store`` 提供策略与投票，两者都通过协议注入，
    不绑定具体实现。
    """

    def __init__(self, interrupts: InterruptStore, store: ApprovalStore) -> None:
        self._interrupts = interrupts
        self._store = store

    # ---------------------------------------------------------------- 挂策略
    def open(
        self,
        approval_id: str,
        policy: ApprovalPolicy,
        *,
        now: datetime | None = None,
    ) -> ApprovalRequest:
        """给一个已存在的审批挂上策略。重复挂会覆盖（策略是配置，允许修正）。"""
        request = ApprovalRequest.create(approval_id, policy, now=now)
        self._store.attach(request)
        return request

    def request_of(self, approval_id: str) -> ApprovalRequest:
        return self._store.request_of(approval_id)

    def should_retry(self, approval_id: str) -> bool:
        """驳回后是否应重跑节点。调用方不必自己去翻策略。"""
        return self._store.request_of(approval_id).policy.on_reject is RejectAction.RETRY

    # ---------------------------------------------------------------- 投票
    def decide(
        self,
        approval_id: str,
        approver: str,
        decision: Decision,
        reason: str = "",
    ) -> PendingInterrupt:
        """记录一张票；达到阈值时把状态跃迁到终态并返回最新记录。

        顺序固定：**先查终态、再查授权、最后才记票**。反过来的话，一张无效票会
        先落库再报错，审计里就多出一条本不该存在的记录。
        """
        request = self._store.request_of(approval_id)
        record = self._interrupts.get(approval_id)
        if record.is_terminal:
            raise AlreadyResolvedError(approval_id, record.status)

        policy = request.policy
        if policy.assignees and approver not in policy.assignees:
            raise UnauthorizedApproverError(approver, policy.assignees)

        # record 内部原子查重：并发同一身份投票时只会有一张落库
        self._store.record(
            ApprovalDecision(
                approval_id=approval_id,
                approver=approver,
                decision=decision,
                reason=reason,
            )
        )

        verdict = evaluate(policy, self._store.decisions_of(approval_id))
        if verdict is None:
            return self._interrupts.get(approval_id)

        return self._interrupts.resolve(
            approval_id,
            InterruptStatus.APPROVED if verdict is Decision.APPROVE else InterruptStatus.REJECTED,
            by=approver,
            reason=reason,
        )

    # ---------------------------------------------------------------- 超时
    def get(self, approval_id: str, *, now: datetime | None = None) -> PendingInterrupt:
        """读取审批；若已过期则**先结算再返回**。

        保证调用方永远看不到一条「已过截止时间却仍标 pending」的记录——
        否则每个读的地方都得自己判一次过期，总有一处会忘。
        """
        record = self._interrupts.get(approval_id)
        if record.status is not InterruptStatus.PENDING:
            return record
        settled = self._settle(record, now=now)
        return settled if settled is not None else record

    def sweep_expired(self, *, now: datetime | None = None) -> tuple[PendingInterrupt, ...]:
        """批量结算所有已过期的待审批，返回被结算的记录。

        供调度器或请求入口定期调用。没挂策略的记录会跳过——不知道 ``on_timeout``
        就不能替人做决定。
        """
        settled: list[PendingInterrupt] = []
        for record in self._interrupts.pending():
            done = self._settle(record, now=now)
            if done is not None:
                settled.append(done)
        return tuple(settled)

    # ---------------------------------------------------------------- 内部
    def _settle(
        self, record: PendingInterrupt, *, now: datetime | None = None
    ) -> PendingInterrupt | None:
        """单条超时结算；不该结算时返回 ``None``。"""
        if record.status is not InterruptStatus.PENDING:
            return None
        if not self._store.has_request(record.approval_id):
            return None
        request = self._store.request_of(record.approval_id)
        if not is_expired(request.deadline, now=now):
            return None

        action = request.policy.on_timeout
        return self._interrupts.resolve(
            record.approval_id,
            _TIMEOUT_TO_STATUS[action],
            by=SYSTEM_TIMEOUT,
            reason=f"超过截止时间未处理（on_timeout={action.value}）",
        )
