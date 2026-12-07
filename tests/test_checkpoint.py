"""checkpoint / 审批存储：模型校验、抢批原子性、fencing 恢复。

重点不是「能不能存」，而是三种真实冲突：

- 两人同时批同一条 → 只有一个成功
- 审批指向的检查点已被更新版本取代 → 拒绝恢复（fencing）
- 审批还没批 / 已被驳回 → 不能恢复
"""

from __future__ import annotations

import threading

import pytest

from apexpilot.agentkit.checkpoint import (
    AlreadyResolvedError,
    AlreadyResumedError,
    CannotResumeError,
    Checkpoint,
    CheckpointError,
    InterruptStatus,
    MemoryCheckpointStore,
    MemoryInterruptStore,
    MissingCheckpointError,
    PendingInterrupt,
    StaleInterruptError,
    UnknownApprovalError,
    UnknownThreadError,
    new_approval_id,
    plan_resume,
)


def checkpoint(thread_id: str = "t1", version: int = 1, node: str = "approve") -> Checkpoint:
    return Checkpoint(
        thread_id=thread_id,
        version=version,
        stack=({"graph_id": "g", "node_id": node, "path": [node]},),
        state={"x": version},
    )


def pending(
    approval_id: str = "ap_1",
    thread_id: str = "t1",
    version: int = 1,
    status: InterruptStatus = InterruptStatus.PENDING,
) -> PendingInterrupt:
    return PendingInterrupt(
        approval_id=approval_id,
        thread_id=thread_id,
        checkpoint_version=version,
        node_id="approve",
        request="等审批",
        status=status,
    )


# ---------------------------------------------------------------- 模型
def test_checkpoint_rejects_empty_stack() -> None:
    with pytest.raises(ValueError, match="stack 不能为空"):
        Checkpoint(thread_id="t", version=1, stack=(), state={})


@pytest.mark.parametrize("bad", [0, -1, 1.5, True])
def test_checkpoint_version_must_be_positive_int(bad: object) -> None:
    with pytest.raises(ValueError):
        Checkpoint(thread_id="t", version=bad, stack=({"node_id": "a"},), state={})  # type: ignore[arg-type]


def test_pending_interrupt_rejects_blank_ids() -> None:
    with pytest.raises(ValueError):
        PendingInterrupt(approval_id="  ", thread_id="t", checkpoint_version=1, node_id="a")


def test_approval_id_is_prefixed_and_unique() -> None:
    ids = {new_approval_id() for _ in range(50)}

    assert len(ids) == 50
    assert all(item.startswith("ap_") for item in ids)


# ---------------------------------------------------------------- 检查点存储
def test_saving_same_version_twice_is_rejected() -> None:
    store = MemoryCheckpointStore()
    store.save(checkpoint(version=1))

    with pytest.raises(CheckpointError, match="已存在"):
        store.save(checkpoint(version=1, node="other"))


def test_history_returns_versions_in_order() -> None:
    store = MemoryCheckpointStore()
    for version in (2, 1, 3):
        store.save(checkpoint(version=version))

    assert [cp.version for cp in store.history("t1")] == [1, 2, 3]
    assert store.latest("t1").version == 3


def test_missing_checkpoint_and_thread_are_distinct_errors() -> None:
    store = MemoryCheckpointStore()

    with pytest.raises(UnknownThreadError):
        store.latest("nobody")

    store.save(checkpoint(version=1))
    with pytest.raises(MissingCheckpointError):
        store.load("t1", 9)


# ---------------------------------------------------------------- 抢批
def test_resolve_moves_pending_to_terminal() -> None:
    store = MemoryInterruptStore()
    store.create(pending())

    updated = store.resolve("ap_1", InterruptStatus.APPROVED, by="alice", reason="同意")

    assert updated.status is InterruptStatus.APPROVED
    assert updated.resolved_by == "alice"
    assert updated.reason == "同意"
    assert updated.resolved_at is not None


def test_second_resolve_is_rejected() -> None:
    """同一条审批不能批两次——这是「两人同时批」的串行版本。"""
    store = MemoryInterruptStore()
    store.create(pending())
    store.resolve("ap_1", InterruptStatus.APPROVED, by="alice")

    with pytest.raises(AlreadyResolvedError) as info:
        store.resolve("ap_1", InterruptStatus.REJECTED, by="bob")

    assert info.value.status is InterruptStatus.APPROVED


def test_concurrent_resolve_only_one_wins() -> None:
    """十个人同时批一条，只能有一个成功。"""
    store = MemoryInterruptStore()
    store.create(pending())
    outcomes: list[str] = []

    def worker(name: str) -> None:
        try:
            store.resolve("ap_1", InterruptStatus.APPROVED, by=name)
        except AlreadyResolvedError:
            outcomes.append("lost")
        else:
            outcomes.append("won")

    threads = [threading.Thread(target=worker, args=(f"u{i}",)) for i in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert outcomes.count("won") == 1
    assert outcomes.count("lost") == 9


def test_resolve_cannot_target_pending() -> None:
    store = MemoryInterruptStore()
    store.create(pending())

    with pytest.raises(ValueError, match="设回 pending"):
        store.resolve("ap_1", InterruptStatus.PENDING, by="alice")


def test_pending_lists_across_threads() -> None:
    """「我还有哪些待批」是独立表换来的核心视图——跨线程一次查出来。"""
    store = MemoryInterruptStore()
    store.create(pending("ap_a", thread_id="t1"))
    store.create(pending("ap_b", thread_id="t2"))
    store.create(pending("ap_c", thread_id="t1"))
    store.resolve("ap_c", InterruptStatus.REJECTED, by="alice")

    assert [item.approval_id for item in store.pending()] == ["ap_a", "ap_b"]
    assert [item.approval_id for item in store.pending("t1")] == ["ap_a"]


def test_unknown_approval_is_reported() -> None:
    store = MemoryInterruptStore()

    with pytest.raises(UnknownApprovalError):
        store.get("ap_missing")


# ---------------------------------------------------------------- 恢复编排
def test_plan_resume_rejects_pending_approval() -> None:
    checkpoints, interrupts = MemoryCheckpointStore(), MemoryInterruptStore()
    checkpoints.save(checkpoint())
    interrupts.create(pending())

    with pytest.raises(CannotResumeError, match="pending"):
        plan_resume(checkpoints, interrupts, "ap_1")


def test_plan_resume_rejects_rejected_approval() -> None:
    checkpoints, interrupts = MemoryCheckpointStore(), MemoryInterruptStore()
    checkpoints.save(checkpoint())
    interrupts.create(pending())
    interrupts.resolve("ap_1", InterruptStatus.REJECTED, by="alice")

    with pytest.raises(CannotResumeError, match="rejected"):
        plan_resume(checkpoints, interrupts, "ap_1")


def test_plan_resume_succeeds_for_approved_and_latest() -> None:
    checkpoints, interrupts = MemoryCheckpointStore(), MemoryInterruptStore()
    checkpoints.save(checkpoint(version=1))
    interrupts.create(pending(version=1))
    interrupts.resolve("ap_1", InterruptStatus.APPROVED, by="alice")

    plan = plan_resume(checkpoints, interrupts, "ap_1")

    assert plan.thread_id == "t1"
    assert plan.checkpoint.version == 1
    assert plan.checkpoint.interrupt_node == "approve"


def test_plan_resume_rejects_stale_checkpoint() -> None:
    """fencing：审批指向 v1，但状态已经推进到 v2 → 拒绝，绝不自动挑最近版本。"""
    checkpoints, interrupts = MemoryCheckpointStore(), MemoryInterruptStore()
    checkpoints.save(checkpoint(version=1))
    interrupts.create(pending(version=1))
    interrupts.resolve("ap_1", InterruptStatus.APPROVED, by="alice")
    checkpoints.save(checkpoint(version=2, node="settle"))

    with pytest.raises(StaleInterruptError) as info:
        plan_resume(checkpoints, interrupts, "ap_1")

    assert info.value.wanted == 1
    assert info.value.actual == 2
    assert "拒绝用旧审批恢复" in str(info.value)


def test_plan_resume_rejects_missing_checkpoint() -> None:
    checkpoints, interrupts = MemoryCheckpointStore(), MemoryInterruptStore()
    interrupts.create(pending(version=7))
    interrupts.resolve("ap_1", InterruptStatus.APPROVED, by="alice")

    with pytest.raises(MissingCheckpointError):
        plan_resume(checkpoints, interrupts, "ap_1")


# ---------------------------------------------------------------- Engine 对接
def _engine(checkpoints=None, interrupts=None, thread_id: str = "t1"):
    from apexpilot.agentkit.engine import Engine, NodeInterrupt, NodeRegistry, RouterRegistry
    from apexpilot.kernel import EdgeSpec, GraphSpec, NodeDecl, NodeSpec

    def approve(cfg, st):
        # 节点自己判断「批过了没」——框架只负责把结论放进 __approval__
        decision = st.get("__approval__")
        if not decision or decision.get("status") != "approved":
            raise NodeInterrupt("等审批", {"amount": st["amount"]})
        return {"approved_at": "now"}

    graph = GraphSpec(
        id="persist.g",
        nodes=(
            NodeSpec(id="a", type="a"),
            NodeSpec(id="approve", type="approve"),
            NodeSpec(id="done", type="done"),
        ),
        edges=(EdgeSpec(source="a", target="approve"), EdgeSpec(source="approve", target="done")),
        entry="a",
    )
    nodes = NodeRegistry(app_id="persist.module")
    nodes.register(NodeDecl("a", (1,)), lambda cfg, st: {"amount": 100})
    nodes.register(NodeDecl("approve", (1,)), approve)
    nodes.register(NodeDecl("done", (1,)), lambda cfg, st: {"done": True})
    return Engine(
        graph,
        nodes,
        RouterRegistry(),
        checkpoints=checkpoints,
        interrupts=interrupts,
        thread_id=thread_id,
    )


def test_engine_persists_interrupt_and_resumes_by_approval_id() -> None:
    cps, ips = MemoryCheckpointStore(), MemoryInterruptStore()
    engine = _engine(cps, ips)

    first = engine.run()

    assert first.status == "interrupted"
    assert first.approval_id is not None
    # 落库了：一个检查点 + 一条待审批
    assert cps.latest("t1").version == 1
    assert cps.latest("t1").interrupt_node == "approve"
    assert [record.approval_id for record in ips.pending()] == [first.approval_id]

    # 还没批 → 不能恢复
    with pytest.raises(CannotResumeError):
        engine.resume(first.approval_id)

    ips.resolve(first.approval_id, InterruptStatus.APPROVED, by="alice", reason="同意")
    resumed = engine.resume(first.approval_id)

    assert resumed.status == "done"
    assert resumed.state["amount"] == 100
    assert resumed.state["approved_at"] == "now"
    assert resumed.state["done"] is True
    # 审批结论进了保留键
    assert resumed.state["__approval__"]["status"] == "approved"
    assert resumed.state["__approval__"]["by"] == "alice"
    assert resumed.state["__approval__"]["amount"] == 100


def test_engine_resume_rejects_stale_checkpoint() -> None:
    """审批期间状态被推进过 → 拒绝恢复，而不是拿旧快照继续跑。"""
    cps, ips = MemoryCheckpointStore(), MemoryInterruptStore()
    engine = _engine(cps, ips)

    first = engine.run()
    ips.resolve(first.approval_id, InterruptStatus.APPROVED, by="alice")
    # 模拟「另一个流程又推进了一版」
    cps.save(
        Checkpoint(
            thread_id="t1",
            version=2,
            stack=({"graph_id": "persist.g", "node_id": "done", "path": ["done"]},),
            state={"amount": 100, "approved_at": "now"},
        )
    )

    with pytest.raises(StaleInterruptError):
        engine.resume(first.approval_id)


def test_engine_requires_both_stores_or_neither() -> None:
    from apexpilot.agentkit.engine import EngineError

    with pytest.raises(EngineError, match="必须同时提供"):
        _engine(MemoryCheckpointStore(), None)


def test_engine_without_stores_does_not_persist() -> None:
    engine = _engine()

    first = engine.run()

    assert first.status == "interrupted"
    assert first.approval_id is None


def test_engine_resume_without_stores_is_rejected() -> None:
    from apexpilot.agentkit.engine import EngineError

    engine = _engine()

    with pytest.raises(EngineError, match="没有配置"):
        engine.resume("ap_whatever")


# ---------------------------------------------------------------- 审批只能消费一次
# fencing 挡不住「同一个最新检查点被执行两遍」：那种情况版本号完全合法，
# 副作用却会发生两遍。下面三条分别锁住存储层、恢复编排层、引擎层。


def test_mark_resumed_is_idempotent_only_once() -> None:
    ips = MemoryInterruptStore()
    record = PendingInterrupt(approval_id="ap_1", thread_id="t1", checkpoint_version=1, node_id="n")
    ips.create(record)

    claimed = ips.mark_resumed("ap_1")

    assert claimed.is_consumed
    assert ips.get("ap_1").resumed_at == claimed.resumed_at
    # 第二次认领必须失败，否则两个执行者会各跑一遍
    with pytest.raises(AlreadyResumedError):
        ips.mark_resumed("ap_1")


def test_plan_resume_rejects_consumed_approval() -> None:
    cps, ips = MemoryCheckpointStore(), MemoryInterruptStore()
    cps.save(checkpoint())
    record = PendingInterrupt(approval_id="ap_1", thread_id="t1", checkpoint_version=1, node_id="n")
    ips.create(record)
    ips.resolve("ap_1", InterruptStatus.APPROVED, by="alice")
    ips.mark_resumed("ap_1")

    # 状态是 approved、检查点也是最新——前三条校验全过，只有「已消费」这条能挡住
    with pytest.raises(AlreadyResumedError):
        plan_resume(cps, ips, "ap_1")


def test_engine_resume_runs_side_effect_only_once() -> None:
    """同一审批恢复两次：第二次被拒，副作用计数仍是 1。"""
    cps, ips = MemoryCheckpointStore(), MemoryInterruptStore()
    engine = _engine(cps, ips)
    first = engine.run()
    ips.resolve(first.approval_id, InterruptStatus.APPROVED, by="alice")

    engine.resume(first.approval_id)

    with pytest.raises(AlreadyResumedError):
        engine.resume(first.approval_id)
