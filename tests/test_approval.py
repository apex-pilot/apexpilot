"""审批：谁批、几人批、超时怎么办、驳回后去哪。

每条用例对应规格 §7 的一行验收标准。聚合规则那部分用纯函数直接测——
业务判定不该靠集成测试间接验证。
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest

from apexpilot.agentkit.approval import (
    SYSTEM_TIMEOUT,
    ApprovalDecision,
    ApprovalMode,
    ApprovalPolicy,
    ApprovalService,
    Decision,
    DuplicateDecisionError,
    MemoryApprovalStore,
    RejectAction,
    TimeoutAction,
    UnauthorizedApproverError,
    UnknownPolicyError,
    evaluate,
    is_expired,
)
from apexpilot.agentkit.checkpoint import (
    AlreadyResolvedError,
    CannotResumeError,
    InterruptStatus,
    MemoryCheckpointStore,
    MemoryInterruptStore,
    PendingInterrupt,
    plan_resume,
)

BASE = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def make_service():  # noqa: ANN201 - 测试辅助
    ips = MemoryInterruptStore()
    store = MemoryApprovalStore()
    return ApprovalService(ips, store), ips, store


def open_interrupt(
    ips: MemoryInterruptStore,
    *,
    approval_id: str = "ap_1",
    thread_id: str = "t1",
    version: int = 1,
    node_id: str = "approve",
    deadline: str | None = None,
) -> PendingInterrupt:
    record = PendingInterrupt(
        approval_id=approval_id,
        thread_id=thread_id,
        checkpoint_version=version,
        node_id=node_id,
        deadline=deadline,
    )
    ips.create(record)
    return record


# ------------------------------------------------------------------ 聚合规则
@pytest.mark.parametrize(
    ("mode", "assignees", "required", "votes", "expected"),
    [
        (ApprovalMode.ANY, ("a", "b"), None, [("a", Decision.APPROVE)], Decision.APPROVE),
        (ApprovalMode.ANY, ("a", "b"), None, [], None),
        (ApprovalMode.ALL, ("a", "b"), None, [("a", Decision.APPROVE)], None),
        (
            ApprovalMode.ALL,
            ("a", "b"),
            None,
            [("a", Decision.APPROVE), ("b", Decision.APPROVE)],
            Decision.APPROVE,
        ),
        (ApprovalMode.QUORUM, ("a", "b", "c"), 2, [("a", Decision.APPROVE)], None),
        (
            ApprovalMode.QUORUM,
            ("a", "b", "c"),
            2,
            [("a", Decision.APPROVE), ("c", Decision.APPROVE)],
            Decision.APPROVE,
        ),
        # 一票否决优先于任何赞成票
        (
            ApprovalMode.QUORUM,
            ("a", "b", "c"),
            2,
            [
                ("a", Decision.APPROVE),
                ("b", Decision.APPROVE),
                ("c", Decision.REJECT),
            ],
            Decision.REJECT,
        ),
    ],
)
def test_evaluate(mode, assignees, required, votes, expected) -> None:  # noqa: ANN001
    policy = ApprovalPolicy(assignees=assignees, mode=mode, required=required)
    decisions = [
        ApprovalDecision(approval_id="ap", approver=who, decision=what) for who, what in votes
    ]
    assert evaluate(policy, decisions) is expected


def test_policy_rejects_impossible_configuration() -> None:
    with pytest.raises(ValueError, match="必须给出 required"):
        ApprovalPolicy(mode=ApprovalMode.QUORUM)
    with pytest.raises(ValueError, match="超过可审批人数"):
        ApprovalPolicy(assignees=("a",), mode=ApprovalMode.QUORUM, required=3)
    with pytest.raises(ValueError, match="ALL"):
        ApprovalPolicy(mode=ApprovalMode.ALL)
    with pytest.raises(ValueError, match="只在 QUORUM"):
        ApprovalPolicy(assignees=("a",), required=2)


# ------------------------------------------------------------------ 谁批 / 几人批
def test_any_mode_approves_on_first_vote() -> None:
    service, ips, _store = make_service()
    open_interrupt(ips)
    service.open("ap_1", ApprovalPolicy(assignees=("alice", "bob")))

    record = service.decide("ap_1", "alice", Decision.APPROVE, reason="没问题")

    assert record.status is InterruptStatus.APPROVED
    assert record.resolved_by == "alice"


def test_all_mode_waits_for_everyone() -> None:
    service, ips, _store = make_service()
    open_interrupt(ips)
    service.open("ap_1", ApprovalPolicy(assignees=("alice", "bob"), mode=ApprovalMode.ALL))

    first = service.decide("ap_1", "alice", Decision.APPROVE)
    assert first.status is InterruptStatus.PENDING

    second = service.decide("ap_1", "bob", Decision.APPROVE)
    assert second.status is InterruptStatus.APPROVED


def test_quorum_needs_required_votes() -> None:
    service, ips, _store = make_service()
    open_interrupt(ips)
    service.open(
        "ap_1",
        ApprovalPolicy(assignees=("a", "b", "c"), mode=ApprovalMode.QUORUM, required=2),
    )

    assert service.decide("ap_1", "a", Decision.APPROVE).status is InterruptStatus.PENDING
    assert service.decide("ap_1", "b", Decision.APPROVE).status is InterruptStatus.APPROVED


def test_single_reject_vetoes_even_with_approvals() -> None:
    service, ips, _store = make_service()
    open_interrupt(ips)
    service.open(
        "ap_1",
        ApprovalPolicy(assignees=("a", "b", "c"), mode=ApprovalMode.QUORUM, required=2),
    )

    service.decide("ap_1", "a", Decision.APPROVE)
    record = service.decide("ap_1", "c", Decision.REJECT, reason="金额不对")

    assert record.status is InterruptStatus.REJECTED
    assert record.reason == "金额不对"


def test_empty_assignees_lets_anyone_decide() -> None:
    service, ips, _store = make_service()
    open_interrupt(ips)
    service.open("ap_1", ApprovalPolicy())

    assert service.decide("ap_1", "whoever", Decision.APPROVE).status is InterruptStatus.APPROVED


# ------------------------------------------------------------------ 准入
def test_duplicate_vote_rejected() -> None:
    service, ips, _store = make_service()
    open_interrupt(ips)
    service.open("ap_1", ApprovalPolicy(assignees=("a", "b"), mode=ApprovalMode.ALL))

    service.decide("ap_1", "a", Decision.APPROVE)
    with pytest.raises(DuplicateDecisionError):
        service.decide("ap_1", "a", Decision.APPROVE)


def test_unauthorized_approver_rejected() -> None:
    service, ips, _store = make_service()
    open_interrupt(ips)
    service.open("ap_1", ApprovalPolicy(assignees=("alice",)))

    with pytest.raises(UnauthorizedApproverError, match="mallory"):
        service.decide("ap_1", "mallory", Decision.APPROVE)


def test_vote_after_terminal_rejected() -> None:
    service, ips, _store = make_service()
    open_interrupt(ips)
    service.open("ap_1", ApprovalPolicy(assignees=("a", "b")))
    service.decide("ap_1", "a", Decision.APPROVE)

    with pytest.raises(AlreadyResolvedError):
        service.decide("ap_1", "b", Decision.APPROVE)


def test_unknown_policy() -> None:
    service, ips, _store = make_service()
    open_interrupt(ips)

    with pytest.raises(UnknownPolicyError, match="open"):
        service.decide("ap_1", "a", Decision.APPROVE)


def test_invalid_vote_is_not_recorded() -> None:
    """无效票不该落库——先记票再校验会在审计里留下不存在的记录。"""
    service, ips, store = make_service()
    open_interrupt(ips)
    service.open("ap_1", ApprovalPolicy(assignees=("alice",)))

    with pytest.raises(UnauthorizedApproverError):
        service.decide("ap_1", "mallory", Decision.APPROVE)

    assert store.decisions_of("ap_1") == ()


# ------------------------------------------------------------------ 超时
def test_timeout_approve_settles_as_approved() -> None:
    service, ips, _store = make_service()
    open_interrupt(ips)
    service.open(
        "ap_1",
        ApprovalPolicy(timeout_seconds=60, on_timeout=TimeoutAction.APPROVE),
        now=BASE,
    )

    settled = service.sweep_expired(now=BASE + timedelta(seconds=120))

    assert len(settled) == 1
    assert settled[0].status is InterruptStatus.APPROVED
    assert settled[0].resolved_by == SYSTEM_TIMEOUT


def test_timeout_reject_settles_as_rejected() -> None:
    service, ips, _store = make_service()
    open_interrupt(ips)
    service.open(
        "ap_1",
        ApprovalPolicy(timeout_seconds=60, on_timeout=TimeoutAction.REJECT),
        now=BASE,
    )

    settled = service.sweep_expired(now=BASE + timedelta(seconds=120))

    assert settled[0].status is InterruptStatus.REJECTED


def test_timeout_expire_marks_expired_and_blocks_resume() -> None:
    service, ips, _store = make_service()
    cps = MemoryCheckpointStore()
    open_interrupt(ips)
    service.open("ap_1", ApprovalPolicy(timeout_seconds=60), now=BASE)

    settled = service.sweep_expired(now=BASE + timedelta(seconds=120))

    assert settled[0].status is InterruptStatus.EXPIRED
    with pytest.raises(CannotResumeError):
        plan_resume(cps, ips, "ap_1")


def test_get_settles_lazily() -> None:
    """惰性结算：读到的绝不可能是「已过期却还标 pending」的记录。"""
    service, ips, _store = make_service()
    open_interrupt(ips)
    service.open(
        "ap_1",
        ApprovalPolicy(timeout_seconds=60, on_timeout=TimeoutAction.APPROVE),
        now=BASE,
    )

    record = service.get("ap_1", now=BASE + timedelta(seconds=90))

    assert record.status is InterruptStatus.APPROVED


def test_not_yet_expired_stays_pending() -> None:
    service, ips, _store = make_service()
    open_interrupt(ips)
    service.open("ap_1", ApprovalPolicy(timeout_seconds=60), now=BASE)

    assert service.get("ap_1", now=BASE + timedelta(seconds=30)).status is (
        InterruptStatus.PENDING
    )
    assert service.sweep_expired(now=BASE + timedelta(seconds=30)) == ()


def test_sweep_settles_multiple() -> None:
    service, ips, _store = make_service()
    for index in range(3):
        open_interrupt(ips, approval_id=f"ap_{index}")
        service.open(
            f"ap_{index}",
            ApprovalPolicy(timeout_seconds=60, on_timeout=TimeoutAction.REJECT),
            now=BASE,
        )

    settled = service.sweep_expired(now=BASE + timedelta(seconds=120))

    assert len(settled) == 3
    assert all(record.status is InterruptStatus.REJECTED for record in settled)


def test_interrupt_without_policy_is_skipped_by_sweep() -> None:
    service, ips, _store = make_service()
    open_interrupt(ips, deadline="2000-01-01T00:00:00+00:00")

    assert service.sweep_expired(now=BASE) == ()


def test_is_expired_handles_naive_and_aware() -> None:
    assert is_expired(None) is False
    assert is_expired("2000-01-01T00:00:00", now=BASE) is True
    assert is_expired("2099-01-01T00:00:00", now=BASE) is False


# ------------------------------------------------------------------ 并发
def test_concurrent_same_approver_records_one_vote() -> None:
    store = MemoryApprovalStore()
    errors: list[Exception] = []

    def vote() -> None:
        try:
            store.record(
                ApprovalDecision(approval_id="ap", approver="alice", decision=Decision.APPROVE)
            )
        except DuplicateDecisionError as exc:  # 预期内的竞争失败
            errors.append(exc)

    threads = [threading.Thread(target=vote) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(store.decisions_of("ap")) == 1
    assert len(errors) == 7


# ------------------------------------------------------------------ plan_resume 边界
def test_plan_resume_still_defaults_to_approved_only() -> None:
    """回归保护：默认白名单不变，驳回仍不能随手恢复。"""
    _service, ips, _store = make_service()
    cps = MemoryCheckpointStore()
    from apexpilot.agentkit.checkpoint import Checkpoint

    cps.save(
        Checkpoint(
            thread_id="t1",
            version=1,
            stack=({"graph_id": "g", "node_id": "n"},),
            state={},
        )
    )
    open_interrupt(ips)
    ips.resolve("ap_1", InterruptStatus.REJECTED, by="alice")

    with pytest.raises(CannotResumeError):
        plan_resume(cps, ips, "ap_1")

    # 显式放开后可以拿到恢复材料
    plan = plan_resume(
        cps, ips, "ap_1", allowed=(InterruptStatus.APPROVED, InterruptStatus.REJECTED)
    )
    assert plan.interrupt.status is InterruptStatus.REJECTED


def test_reject_action_is_readable_from_policy() -> None:
    service, ips, _store = make_service()
    open_interrupt(ips)
    service.open("ap_1", ApprovalPolicy(on_reject=RejectAction.RETRY))
    assert service.should_retry("ap_1") is True

    service.open("ap_2", ApprovalPolicy(on_reject=RejectAction.ABORT))
    assert service.should_retry("ap_2") is False


# ------------------------------------------------------------------ 与 Engine 端到端
def _engine_with_approval(cps, ips, thread_id: str = "t1"):  # noqa: ANN001, ANN202
    """一张 2 节点图，第二个节点要审批。返回 (engine, 节点看到的审批状态列表)。"""
    from apexpilot.agentkit.engine import Engine, NodeInterrupt, NodeRegistry, RouterRegistry
    from apexpilot.kernel import EdgeSpec, GraphSpec, NodeDecl, NodeSpec

    seen: list[str] = []

    def approve(cfg, st):  # noqa: ANN001, ANN202
        decision = st.get("__approval__")
        if not decision:
            raise NodeInterrupt("等审批", {"amount": st["amount"]})
        seen.append(decision["status"])
        return {"decision": decision["status"]}

    graph = GraphSpec(
        id="appr.g",
        nodes=(NodeSpec(id="a", type="a"), NodeSpec(id="approve", type="approve")),
        edges=(EdgeSpec(source="a", target="approve"),),
        entry="a",
    )
    nodes = NodeRegistry(app_id="appr.module")
    nodes.register(NodeDecl("a", (1,)), lambda cfg, st: {"amount": 100})
    nodes.register(NodeDecl("approve", (1,)), approve)
    engine = Engine(
        graph,
        nodes,
        RouterRegistry(),
        checkpoints=cps,
        interrupts=ips,
        thread_id=thread_id,
    )
    return engine, seen


def test_reject_with_retry_reruns_node_seeing_rejected() -> None:
    """驳回 + RETRY：节点重跑，并能从 __approval__ 读到 rejected。"""
    from apexpilot.agentkit.checkpoint import MemoryCheckpointStore, MemoryInterruptStore

    cps, ips = MemoryCheckpointStore(), MemoryInterruptStore()
    engine, seen = _engine_with_approval(cps, ips)
    service = ApprovalService(ips, MemoryApprovalStore())

    first = engine.run()
    assert first.status == "interrupted"
    assert first.approval_id is not None

    service.open(
        first.approval_id,
        ApprovalPolicy(assignees=("alice",), on_reject=RejectAction.RETRY),
    )
    record = service.decide(first.approval_id, "alice", Decision.REJECT, reason="金额太高")
    assert record.status is InterruptStatus.REJECTED
    assert service.should_retry(first.approval_id) is True

    resumed = engine.resume(first.approval_id, allow_rejected=True)

    assert resumed.status == "done"
    assert resumed.state["decision"] == "rejected"
    assert seen == ["rejected"], "节点应重跑一次，并从保留键读到驳回结论"


def test_rejected_resume_still_fenced() -> None:
    """驳回能恢复，但同样受 fencing 保护：检查点过期就拒绝。"""
    from apexpilot.agentkit.checkpoint import (
        Checkpoint,
        MemoryCheckpointStore,
        MemoryInterruptStore,
        StaleInterruptError,
    )

    cps, ips = MemoryCheckpointStore(), MemoryInterruptStore()
    engine, _seen = _engine_with_approval(cps, ips)
    service = ApprovalService(ips, MemoryApprovalStore())

    first = engine.run()
    service.open(first.approval_id, ApprovalPolicy(on_reject=RejectAction.RETRY))
    service.decide(first.approval_id, "alice", Decision.REJECT)

    # 状态被别处推进：出现更高版本的检查点
    latest = cps.latest("t1")
    cps.save(
        Checkpoint(
            thread_id="t1",
            version=latest.version + 1,
            stack=latest.stack,
            state=dict(latest.state),
        )
    )

    with pytest.raises(StaleInterruptError):
        engine.resume(first.approval_id, allow_rejected=True)
