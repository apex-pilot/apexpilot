"""审批服务（异步）：把票聚合成状态跃迁，并负责超时结算。

与 :mod:`~apexpilot.agentkit.approval.service` 的分工与语义逐条相同，只把 IO 换成
``await``：异步宿主（服务端）不必在事件循环里做同步查询。

两件事同样刻意不做：

- **不起后台线程定时扫**（import 零副作用）；超时靠「读的时候惰性结算」+
  「调用方显式 :meth:`sweep_expired`」。
- **不替调用方决定驳回后怎么走**：只把状态落成 ``REJECTED``，往哪走由调用方按
  :meth:`should_retry` 决定。
"""

from __future__ import annotations

from datetime import datetime

from ..checkpoint import AlreadyResolvedError, InterruptStatus, PendingInterrupt
from ..checkpoint.async_stores import AsyncInterruptStore
from .async_stores import AsyncApprovalStore
from .errors import UnauthorizedApproverError
from .models import (
    ApprovalDecision,
    ApprovalPolicy,
    ApprovalRequest,
    Decision,
    RejectAction,
    is_expired,
)
from .policy import evaluate

# 超时结算的标记与状态映射在同步版里，复用同一份——两处各写一份迟早会不一致，
# 而「超时到底算通过还是过期」正是不该出现两种答案的地方。
from .service import _TIMEOUT_TO_STATUS, SYSTEM_TIMEOUT

__all__ = ("AsyncApprovalService", "SYSTEM_TIMEOUT")


class AsyncApprovalService:
    """审批业务语义的入口（异步）。

    ``interrupts`` 提供状态机，``store`` 提供策略与投票，两者都通过协议注入，
    不绑定具体实现。
    """

    def __init__(self, interrupts: AsyncInterruptStore, store: AsyncApprovalStore) -> None:
        self._interrupts = interrupts
        self._store = store

    # ---------------------------------------------------------------- 挂策略
    async def open(
        self,
        approval_id: str,
        policy: ApprovalPolicy,
        *,
        now: datetime | None = None,
    ) -> ApprovalRequest:
        """给一个已存在的审批挂上策略。重复挂会覆盖（策略是配置，允许修正）。"""
        request = ApprovalRequest.create(approval_id, policy, now=now)
        await self._store.attach(request)
        return request

    async def request_of(self, approval_id: str) -> ApprovalRequest:
        return await self._store.request_of(approval_id)

    async def should_retry(self, approval_id: str) -> bool:
        """驳回后是否应重跑节点。调用方不必自己去翻策略。"""
        request = await self._store.request_of(approval_id)
        return request.policy.on_reject is RejectAction.RETRY

    # ---------------------------------------------------------------- 投票
    async def decide(
        self,
        approval_id: str,
        approver: str,
        decision: Decision,
        reason: str = "",
    ) -> PendingInterrupt:
        """记录一张票；达到阈值时把状态跃迁到终态并返回最新记录。

        顺序与同步版一致：**先查终态、再查授权、最后才记票**。反过来的话，一张无效票会
        先落库再报错，审计里就多出一条本不该存在的记录。
        """
        request = await self._store.request_of(approval_id)
        record = await self._interrupts.get(approval_id)
        if record.is_terminal:
            raise AlreadyResolvedError(approval_id, record.status)

        policy = request.policy
        if policy.assignees and approver not in policy.assignees:
            raise UnauthorizedApproverError(approver, policy.assignees)

        await self._store.record(
            ApprovalDecision(
                approval_id=approval_id,
                approver=approver,
                decision=decision,
                reason=reason,
            )
        )

        verdict = evaluate(policy, await self._store.decisions_of(approval_id))
        if verdict is None:
            return await self._interrupts.get(approval_id)

        return await self._interrupts.resolve(
            approval_id,
            InterruptStatus.APPROVED if verdict is Decision.APPROVE else InterruptStatus.REJECTED,
            by=approver,
            reason=reason,
        )

    # ---------------------------------------------------------------- 超时
    async def get(self, approval_id: str, *, now: datetime | None = None) -> PendingInterrupt:
        """读取审批；若已过期则**先结算再返回**。

        保证调用方永远看不到一条「已过截止时间却仍标 pending」的记录——否则每个读的
        地方都得自己判一次过期，总有一处会忘。
        """
        record = await self._interrupts.get(approval_id)
        if record.status is not InterruptStatus.PENDING:
            return record
        settled = await self._settle(record, now=now)
        return settled if settled is not None else record

    async def sweep_expired(
        self, *, now: datetime | None = None
    ) -> tuple[PendingInterrupt, ...]:
        """批量结算所有已过期的待审批，返回被结算的记录。

        没挂策略的记录会跳过——不知道 ``on_timeout`` 就不能替人做决定。
        """
        settled: list[PendingInterrupt] = []
        for record in await self._interrupts.pending():
            done = await self._settle(record, now=now)
            if done is not None:
                settled.append(done)
        return tuple(settled)

    # ---------------------------------------------------------------- 内部
    async def _settle(
        self, record: PendingInterrupt, *, now: datetime | None = None
    ) -> PendingInterrupt | None:
        """单条超时结算；不该结算时返回 ``None``。"""
        if record.status is not InterruptStatus.PENDING:
            return None
        if not await self._store.has_request(record.approval_id):
            return None
        request = await self._store.request_of(record.approval_id)
        if not is_expired(request.deadline, now=now):
            return None

        action = request.policy.on_timeout
        return await self._interrupts.resolve(
            record.approval_id,
            _TIMEOUT_TO_STATUS[action],
            by=SYSTEM_TIMEOUT,
            reason=f"超过截止时间未处理（on_timeout={action.value}）",
        )
