"""SQL 后端的验证。

三个实现共用 ``tests/sqlite_support.py`` 的 sqlite 桩——底层是真实驱动，
所以这里能测到 SQL 层面的行为（约束、条件更新、排序），而不只是字典操作。

重点覆盖内存版**测不到**的东西：版本号唯一约束、``UPDATE ... WHERE status``
的输赢判定、``INSERT ... WHERE NOT EXISTS`` 的去重原子性。
"""

from __future__ import annotations

import pytest

from apexpilot.agentkit.approval import (
    ApprovalDecision,
    ApprovalMode,
    ApprovalPolicy,
    ApprovalRequest,
    ApprovalStore,
    Decision,
    MemoryApprovalStore,
    RejectAction,
    SqlApprovalStore,
    TimeoutAction,
)
from apexpilot.agentkit.approval.errors import DuplicateDecisionError, UnknownPolicyError
from apexpilot.agentkit.checkpoint import (
    Checkpoint,
    CheckpointStore,
    InterruptStatus,
    InterruptStore,
    MemoryCheckpointStore,
    MissingCheckpointError,
    PendingInterrupt,
    SqlCheckpointStore,
    SqlInterruptStore,
    StaleInterruptError,
    UnknownApprovalError,
    UnknownThreadError,
)
from apexpilot.agentkit.checkpoint.errors import AlreadyResolvedError, CheckpointError
from sqlite_support import SqliteRelationalStore


@pytest.fixture()
def db() -> SqliteRelationalStore:
    store = SqliteRelationalStore()
    try:
        yield store
    finally:
        store.close()


def checkpoint(thread_id: str = "t1", version: int = 1, node: str = "approve") -> Checkpoint:
    return Checkpoint(
        thread_id=thread_id,
        version=version,
        stack=({"graph_id": "g", "node_id": node, "path": [node]},),
        state={"x": version},
        event_offset=version * 10,
    )


def pending(
    approval_id: str = "ap_1",
    thread_id: str = "t1",
    version: int = 1,
) -> PendingInterrupt:
    return PendingInterrupt(
        approval_id=approval_id,
        thread_id=thread_id,
        checkpoint_version=version,
        node_id="approve",
        request="等审批",
        payload={"amount": 100, "nested": {"why": "超过阈值"}},
        deadline=None,
    )


# ---------------------------------------------------------------- 协议一致性
def test_sql_stores_satisfy_protocols(db: SqliteRelationalStore) -> None:
    assert isinstance(SqlCheckpointStore(db), CheckpointStore)
    assert isinstance(SqlInterruptStore(db), InterruptStore)
    assert isinstance(SqlApprovalStore(db), ApprovalStore)


# ---------------------------------------------------------------- 检查点
def test_sql_checkpoint_roundtrip(db: SqliteRelationalStore) -> None:
    store = SqlCheckpointStore(db)
    original = checkpoint()

    store.save(original)
    loaded = store.load("t1", 1)

    assert loaded.thread_id == "t1"
    assert loaded.version == 1
    assert loaded.stack == original.stack
    assert loaded.state == {"x": 1}
    assert loaded.event_offset == 10
    assert loaded.created_at == original.created_at


def test_sql_checkpoint_rejects_duplicate_version(db: SqliteRelationalStore) -> None:
    """版本号必须唯一——覆盖会让 fencing token 失效。"""
    store = SqlCheckpointStore(db)
    store.save(checkpoint())

    with pytest.raises(CheckpointError, match="已存在"):
        store.save(checkpoint())


def test_sql_checkpoint_load_missing(db: SqliteRelationalStore) -> None:
    with pytest.raises(MissingCheckpointError):
        SqlCheckpointStore(db).load("t1", 1)


def test_sql_checkpoint_latest_picks_highest_version(db: SqliteRelationalStore) -> None:
    store = SqlCheckpointStore(db)
    for version in (1, 3, 2):
        store.save(checkpoint(version=version))

    assert store.latest("t1").version == 3


def test_sql_checkpoint_latest_unknown_thread(db: SqliteRelationalStore) -> None:
    with pytest.raises(UnknownThreadError):
        SqlCheckpointStore(db).latest("nope")


def test_sql_checkpoint_history_is_version_ordered(db: SqliteRelationalStore) -> None:
    store = SqlCheckpointStore(db)
    for version in (3, 1, 2):
        store.save(checkpoint(version=version))

    assert [item.version for item in store.history("t1")] == [1, 2, 3]


def test_sql_checkpoint_state_survives_nested_structures(db: SqliteRelationalStore) -> None:
    store = SqlCheckpointStore(db)
    state = {"messages": [{"role": "user", "content": "你好"}], "meta": {"tokens": 12, "ok": True}}
    store.save(
        Checkpoint(
            thread_id="t1",
            version=1,
            stack=({"node_id": "a", "path": ["a", "b"]},),
            state=state,
        )
    )

    loaded = store.load("t1", 1)

    assert loaded.state == state
    assert loaded.stack[0]["path"] == ["a", "b"]


def test_sql_checkpoint_rejects_unserializable_state(db: SqliteRelationalStore) -> None:
    """不可 JSON 化的状态必须当场报错，不能 default=str 悄悄存成字符串。"""
    store = SqlCheckpointStore(db)
    bad = Checkpoint(thread_id="t1", version=1, stack=({"node_id": "a"},), state={"s": {1, 2}})  # type: ignore[dict-item]

    with pytest.raises(CheckpointError, match="无法序列化为 JSON"):
        store.save(bad)


# ---------------------------------------------------------------- 中断记录
def test_sql_interrupt_create_and_get(db: SqliteRelationalStore) -> None:
    store = SqlInterruptStore(db)
    store.create(pending())

    record = store.get("ap_1")

    assert record.status is InterruptStatus.PENDING
    assert record.payload == {"amount": 100, "nested": {"why": "超过阈值"}}


def test_sql_interrupt_rejects_duplicate_create(db: SqliteRelationalStore) -> None:
    store = SqlInterruptStore(db)
    store.create(pending())

    with pytest.raises(CheckpointError, match="已存在"):
        store.create(pending())


def test_sql_interrupt_get_unknown(db: SqliteRelationalStore) -> None:
    with pytest.raises(UnknownApprovalError):
        SqlInterruptStore(db).get("nope")


def test_sql_interrupt_resolve_moves_to_terminal(db: SqliteRelationalStore) -> None:
    store = SqlInterruptStore(db)
    store.create(pending())

    resolved = store.resolve("ap_1", InterruptStatus.APPROVED, by="alice", reason="ok")

    assert resolved.status is InterruptStatus.APPROVED
    assert resolved.resolved_by == "alice"
    assert resolved.reason == "ok"
    assert resolved.resolved_at is not None


def test_sql_interrupt_resolve_twice_raises(db: SqliteRelationalStore) -> None:
    store = SqlInterruptStore(db)
    store.create(pending())
    store.resolve("ap_1", InterruptStatus.APPROVED, by="alice")

    with pytest.raises(AlreadyResolvedError):
        store.resolve("ap_1", InterruptStatus.REJECTED, by="bob")


def test_sql_interrupt_resolve_loses_race(db: SqliteRelationalStore) -> None:
    """覆盖「读到 pending 之后、UPDATE 之前被别人抢先」的分支。

    单进程内存库造不出真并发，所以直接把库改掉来模拟：读到的是旧快照，
    条件更新影响 0 行，此时必须抛冲突而不是假装成功。
    """
    store = SqlInterruptStore(db)
    store.create(pending())
    original_get = store.get
    raced = {"done": False}

    def racing_get(approval_id: str) -> PendingInterrupt:
        record = original_get(approval_id)
        if not raced["done"]:
            raced["done"] = True
            db.execute(
                f"UPDATE {store.table} SET status = ? WHERE approval_id = ?",
                (InterruptStatus.APPROVED.value, approval_id),
            )
        return record

    store.get = racing_get  # type: ignore[method-assign]

    with pytest.raises(AlreadyResolvedError):
        store.resolve("ap_1", InterruptStatus.REJECTED, by="bob")


def test_sql_interrupt_pending_sorted_and_filtered(db: SqliteRelationalStore) -> None:
    store = SqlInterruptStore(db)
    store.create(pending(approval_id="ap_b", thread_id="t2"))
    store.create(pending(approval_id="ap_a", thread_id="t1"))
    store.create(pending(approval_id="ap_c", thread_id="t1"))
    store.resolve("ap_c", InterruptStatus.APPROVED, by="alice")

    everything = store.pending()
    only_t1 = store.pending("t1")

    assert [item.approval_id for item in everything] == ["ap_a", "ap_b"]
    assert [item.approval_id for item in only_t1] == ["ap_a"]


# ---------------------------------------------------------------- 审批策略与投票
def test_sql_approval_attach_and_request_roundtrip(db: SqliteRelationalStore) -> None:
    store = SqlApprovalStore(db)
    policy = ApprovalPolicy(
        assignees=("alice", "bob", "carol"),
        mode=ApprovalMode.QUORUM,
        required=2,
        timeout_seconds=3600.0,
        on_timeout=TimeoutAction.REJECT,
        on_reject=RejectAction.RETRY,
    )
    store.attach(
        ApprovalRequest(approval_id="ap_1", policy=policy, deadline="2026-01-01T00:00:00Z")
    )

    loaded = store.request_of("ap_1")

    assert loaded.policy == policy
    assert loaded.deadline == "2026-01-01T00:00:00Z"
    assert store.has_request("ap_1") is True


def test_sql_approval_unknown_policy(db: SqliteRelationalStore) -> None:
    with pytest.raises(UnknownPolicyError):
        SqlApprovalStore(db).request_of("nope")


def test_sql_approval_attach_overwrites(db: SqliteRelationalStore) -> None:
    """策略是配置，允许修正；但覆盖后只能看到新策略。"""
    store = SqlApprovalStore(db)
    store.attach(ApprovalRequest(approval_id="ap_1", policy=ApprovalPolicy()))
    new_policy = ApprovalPolicy(assignees=("alice",), mode=ApprovalMode.ALL)
    store.attach(ApprovalRequest(approval_id="ap_1", policy=new_policy))

    assert store.request_of("ap_1").policy == new_policy


def test_sql_approval_record_preserves_vote_order(db: SqliteRelationalStore) -> None:
    store = SqlApprovalStore(db)
    for approver in ("carol", "alice", "bob"):
        store.record(
            ApprovalDecision(
                approval_id="ap_1", approver=approver, decision=Decision.APPROVE, reason="ok"
            )
        )

    votes = store.decisions_of("ap_1")

    assert [vote.approver for vote in votes] == ["carol", "alice", "bob"]
    assert all(vote.decision is Decision.APPROVE for vote in votes)


def test_sql_approval_duplicate_decision(db: SqliteRelationalStore) -> None:
    """同一个人不能投两次——由 INSERT ... WHERE NOT EXISTS 保证原子去重。"""
    store = SqlApprovalStore(db)
    store.record(ApprovalDecision(approval_id="ap_1", approver="alice", decision=Decision.APPROVE))

    with pytest.raises(DuplicateDecisionError):
        store.record(
            ApprovalDecision(approval_id="ap_1", approver="alice", decision=Decision.REJECT)
        )

    assert len(store.decisions_of("ap_1")) == 1


def test_sql_approval_same_approver_different_approvals(db: SqliteRelationalStore) -> None:
    """去重只针对同一审批——同一个人当然可以批别的事。"""
    store = SqlApprovalStore(db)
    store.record(ApprovalDecision(approval_id="ap_1", approver="alice", decision=Decision.APPROVE))
    store.record(ApprovalDecision(approval_id="ap_2", approver="alice", decision=Decision.APPROVE))

    assert len(store.decisions_of("ap_1")) == 1
    assert len(store.decisions_of("ap_2")) == 1


# ---------------------------------------------------------------- 隔离与一致性
def test_sql_table_prefix_isolates_apps(db: SqliteRelationalStore) -> None:
    """同一个库里按前缀分表，符合「app 实例即租户」。"""
    app_a = SqlCheckpointStore(db, table_prefix="app_a")
    app_b = SqlCheckpointStore(db, table_prefix="app_b")
    app_a.save(checkpoint())

    assert app_b.history("t1") == ()
    with pytest.raises(UnknownThreadError):
        app_b.latest("t1")


def test_sql_rejects_blank_table_prefix(db: SqliteRelationalStore) -> None:
    for factory in (SqlCheckpointStore, SqlInterruptStore, SqlApprovalStore):
        with pytest.raises(ValueError, match="table_prefix"):
            factory(db, table_prefix="   ")


def test_sql_and_memory_checkpoint_stores_agree(db: SqliteRelationalStore) -> None:
    """同一串操作下两个后端给出相同结果——防止 SQL 版和内存版语义漂移。"""
    sql = SqlCheckpointStore(db)
    memory = MemoryCheckpointStore()
    for store in (sql, memory):
        for version in (1, 3, 2):
            store.save(checkpoint(version=version))

    assert [item.version for item in sql.history("t1")] == [
        item.version for item in memory.history("t1")
    ]
    assert sql.latest("t1").version == memory.latest("t1").version == 3
    assert sql.load("t1", 2).stack == memory.load("t1", 2).stack

    # 重复版本两边都要拒绝
    for store in (sql, memory):
        with pytest.raises(CheckpointError, match="已存在"):
            store.save(checkpoint(version=2))

    # 未知线程两边抛同一个异常类型
    for store in (sql, memory):
        with pytest.raises(UnknownThreadError):
            store.latest("nope")


def test_sql_and_memory_approval_stores_agree(db: SqliteRelationalStore) -> None:
    sql = SqlApprovalStore(db)
    memory = MemoryApprovalStore()
    policy = ApprovalPolicy(assignees=("alice", "bob"), mode=ApprovalMode.ALL)

    for store in (sql, memory):
        store.attach(ApprovalRequest(approval_id="ap_1", policy=policy))
        for approver in ("bob", "alice"):
            store.record(
                ApprovalDecision(
                    approval_id="ap_1", approver=approver, decision=Decision.APPROVE
                )
            )

        assert store.has_request("ap_1") is True
        assert store.request_of("ap_1").policy == policy
        assert [vote.approver for vote in store.decisions_of("ap_1")] == ["bob", "alice"]
        with pytest.raises(DuplicateDecisionError):
            store.record(
                ApprovalDecision(
                    approval_id="ap_1", approver="alice", decision=Decision.REJECT
                )
            )


def test_stale_interrupt_error_is_importable() -> None:
    """``StaleInterruptError`` 仍由 checkpoint 包导出（恢复编排依赖它）。"""
    assert issubclass(StaleInterruptError, CheckpointError)
