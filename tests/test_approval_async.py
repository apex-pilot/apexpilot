"""审批的异步服务与存储。

重点不是「能不能 await」，而是三件事：

- 语义必须与同步版逐条一致（同一批操作，两套服务结果相同）——否则宿主从
  ``Engine`` 换到 ``AsyncEngine`` 会悄悄改变行为；
- 判断顺序不能因为改成异步就退化：终态检查排在授权检查之前、授权检查排在记票之前；
- 关系库实现（``AsyncSqlApprovalStore``）的原子查重要真的生效。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from apexpilot.agentkit.approval import (
    SYSTEM_TIMEOUT,
    ApprovalMode,
    ApprovalPolicy,
    AsyncApprovalService,
    AsyncApprovalStore,
    AsyncMemoryApprovalStore,
    AsyncSqlApprovalStore,
    Decision,
    DuplicateDecisionError,
    RejectAction,
    TimeoutAction,
    UnauthorizedApproverError,
    UnknownPolicyError,
)
from apexpilot.agentkit.checkpoint import (
    AlreadyResolvedError,
    AsyncMemoryInterruptStore,
    InterruptStatus,
    PendingInterrupt,
)
from sqlite_support import AsyncSqliteRelationalStore

BASE = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


async def make_service():  # noqa: ANN201 - 测试辅助
    ips = AsyncMemoryInterruptStore()
    store = AsyncMemoryApprovalStore()
    return AsyncApprovalService(ips, store), ips, store


async def open_interrupt(
    ips: AsyncMemoryInterruptStore,
    *,
    approval_id: str = "ap_1",
    deadline: str | None = None,
) -> PendingInterrupt:
    record = PendingInterrupt(
        approval_id=approval_id,
        thread_id="t1",
        checkpoint_version=1,
        node_id="approve",
        deadline=deadline,
    )
    await ips.create(record)
    return record


def test_memory_store_satisfies_protocol():
    assert isinstance(AsyncMemoryApprovalStore(), AsyncApprovalStore)


async def test_any_mode_approves_on_first_vote():
    svc, ips, _store = await make_service()
    await open_interrupt(ips)
    await svc.open("ap_1", ApprovalPolicy(assignees=("u1", "u2"), mode=ApprovalMode.ANY))

    record = await svc.decide("ap_1", "u2", Decision.APPROVE, reason="看着没问题")

    assert record.status is InterruptStatus.APPROVED
    assert record.resolved_by == "u2"


async def test_all_mode_needs_everyone():
    """会签：一个人批完仍是 pending，第二个人批完才通过。"""
    svc, ips, _store = await make_service()
    await open_interrupt(ips)
    await svc.open("ap_1", ApprovalPolicy(assignees=("u1", "u2"), mode=ApprovalMode.ALL))

    first = await svc.decide("ap_1", "u1", Decision.APPROVE)
    assert first.status is InterruptStatus.PENDING

    second = await svc.decide("ap_1", "u2", Decision.APPROVE)
    assert second.status is InterruptStatus.APPROVED


async def test_reject_wins_over_enough_approvals():
    """有人反对就否决——多签的意义是「没人强烈反对」。"""
    svc, ips, _store = await make_service()
    await open_interrupt(ips)
    await svc.open("ap_1", ApprovalPolicy(assignees=("u1", "u2"), mode=ApprovalMode.ALL))

    await svc.decide("ap_1", "u1", Decision.APPROVE)
    record = await svc.decide("ap_1", "u2", Decision.REJECT, reason="有风险")

    assert record.status is InterruptStatus.REJECTED
    assert record.reason == "有风险"


async def test_unauthorized_approver_rejected_before_recording():
    """不在 assignees 里的人投票：报错，且库里不能多出这张票。"""
    svc, ips, store = await make_service()
    await open_interrupt(ips)
    await svc.open("ap_1", ApprovalPolicy(assignees=("u1",)))

    with pytest.raises(UnauthorizedApproverError):
        await svc.decide("ap_1", "intruder", Decision.APPROVE)

    assert list(await store.decisions_of("ap_1")) == []
    assert (await ips.get("ap_1")).status is InterruptStatus.PENDING


async def test_duplicate_vote_rejected():
    svc, ips, _store = await make_service()
    await open_interrupt(ips)
    await svc.open("ap_1", ApprovalPolicy(assignees=("u1", "u2"), mode=ApprovalMode.ALL))
    await svc.decide("ap_1", "u1", Decision.APPROVE)

    with pytest.raises(DuplicateDecisionError):
        await svc.decide("ap_1", "u1", Decision.APPROVE)


async def test_terminal_check_runs_before_authorization():
    """已结算的审批再投：报「已解决」而不是「越权」——顺序反过来会说错原因。"""
    svc, ips, _store = await make_service()
    await open_interrupt(ips)
    await svc.open("ap_1", ApprovalPolicy(assignees=("u1",)))
    await svc.decide("ap_1", "u1", Decision.APPROVE)

    with pytest.raises(AlreadyResolvedError):
        await svc.decide("ap_1", "intruder", Decision.APPROVE)


async def test_should_retry_reads_policy():
    svc, ips, _store = await make_service()
    await open_interrupt(ips)
    await svc.open("ap_1", ApprovalPolicy(assignees=("u1",)))
    assert await svc.should_retry("ap_1") is False

    await open_interrupt(ips, approval_id="ap_2")
    await svc.open(
        "ap_2", ApprovalPolicy(assignees=("u1",), on_reject=RejectAction.RETRY)
    )
    assert await svc.should_retry("ap_2") is True


async def test_unknown_policy_raises():
    svc, ips, _store = await make_service()
    await open_interrupt(ips)
    with pytest.raises(UnknownPolicyError):
        await svc.should_retry("ap_1")


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        (TimeoutAction.REJECT, InterruptStatus.REJECTED),
        (TimeoutAction.APPROVE, InterruptStatus.APPROVED),
        (TimeoutAction.EXPIRE, InterruptStatus.EXPIRED),
    ],
)
async def test_get_settles_expired(action, expected):
    """读的时候惰性结算：调用方不该看到「过了截止时间还标 pending」的记录。"""
    svc, ips, _store = await make_service()
    deadline = BASE + timedelta(seconds=60)
    await open_interrupt(ips, deadline=deadline.isoformat())
    await svc.open(
        "ap_1",
        ApprovalPolicy(assignees=("u1",), timeout_seconds=60, on_timeout=action),
        now=BASE,
    )

    # 还没到点：原样返回 pending，不结算
    early = await svc.get("ap_1", now=BASE + timedelta(seconds=30))
    assert early.status is InterruptStatus.PENDING

    settled = await svc.get("ap_1", now=BASE + timedelta(minutes=5))
    assert settled.status is expected
    assert settled.resolved_by == SYSTEM_TIMEOUT


async def test_sweep_skips_records_without_policy():
    """没挂策略的记录不能替人做决定——不知道 on_timeout 是什么。"""
    svc, ips, _store = await make_service()
    deadline = (BASE + timedelta(seconds=1)).isoformat()
    await open_interrupt(ips, approval_id="ap_naken", deadline=deadline)
    await open_interrupt(ips, approval_id="ap_policy", deadline=deadline)
    await svc.open(
        "ap_policy",
        ApprovalPolicy(assignees=("u1",), timeout_seconds=1, on_timeout=TimeoutAction.REJECT),
        now=BASE,
    )

    settled = await svc.sweep_expired(now=BASE + timedelta(minutes=5))

    assert [r.approval_id for r in settled] == ["ap_policy"]
    assert (await ips.get("ap_naken")).status is InterruptStatus.PENDING


# ------------------------------------------------------------------ 关系库实现
async def test_sql_store_roundtrip():
    db = await AsyncSqliteRelationalStore.open()
    store = AsyncSqlApprovalStore(db)
    ips = AsyncMemoryInterruptStore()
    svc = AsyncApprovalService(ips, store)

    await open_interrupt(ips)
    await svc.open("ap_1", ApprovalPolicy(assignees=("u1", "u2"), mode=ApprovalMode.ALL))
    record = await svc.decide("ap_1", "u1", Decision.APPROVE, reason="ok")

    assert record.status is InterruptStatus.PENDING
    request = await store.request_of("ap_1")
    assert request.policy.mode is ApprovalMode.ALL
    assert [d.approver for d in await store.decisions_of("ap_1")] == ["u1"]

    # 重开一次：策略与票都在库里，不是内存里的副本
    reopened = AsyncSqlApprovalStore(db)
    assert [d.reason for d in await reopened.decisions_of("ap_1")] == ["ok"]
    assert await reopened.has_request("ap_1") is True


async def test_sql_store_duplicate_vote_is_atomic():
    """查重与插入在同一条 SQL 里：换到关系库后「同一身份两票」仍不可能。"""
    db = await AsyncSqliteRelationalStore.open()
    store = AsyncSqlApprovalStore(db)
    ips = AsyncMemoryInterruptStore()
    svc = AsyncApprovalService(ips, store)

    await open_interrupt(ips)
    await svc.open("ap_1", ApprovalPolicy(assignees=("u1", "u2"), mode=ApprovalMode.ALL))
    await svc.decide("ap_1", "u1", Decision.APPROVE)

    with pytest.raises(DuplicateDecisionError):
        await svc.decide("ap_1", "u1", Decision.APPROVE)
