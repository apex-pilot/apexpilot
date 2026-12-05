"""检查点清理策略测试。

清理只回答一件事：**删哪些**。它必须同时满足三条：

1. 保留最近 N 个版本，``latest()`` 永远读得到（否则恢复能力直接坏掉）；
2. 有待审批中断的版本一个都不能删（否则用户点「同意」只会看到「查不到检查点」）；
3. 不同线程互不影响。

第 2 条最容易被漏。它是"清理策略"与"审批恢复"之间唯一但致命的耦合点。
"""

from __future__ import annotations

import pytest

from apexpilot.agentkit.checkpoint import (
    Checkpoint,
    InterruptStatus,
    MemoryCheckpointStore,
    MemoryInterruptStore,
    PendingInterrupt,
    PrunableCheckpointStore,
    SqlCheckpointStore,
    SqlInterruptStore,
    prune_with_interrupts,
)
from sqlite_support import SqliteRelationalStore


def cp(thread: str = "t1", version: int = 1) -> Checkpoint:
    # stack 不能为空：模型层把"空栈"当成"没有可恢复的位置"，构造即拒绝。
    # 这里给一层最小执行栈。
    stack = ({"graph_id": "g", "node_id": "n", "path": []},)
    return Checkpoint(thread_id=thread, version=version, stack=stack, state={"v": version})


def fill(store, thread: str, count: int) -> None:
    for version in range(1, count + 1):
        store.save(cp(thread, version))


@pytest.fixture(params=["memory", "sql"])
def stores(request):
    """两种实现跑同一套断言——行为不一致比没实现更糟。"""
    if request.param == "memory":
        return MemoryCheckpointStore(), MemoryInterruptStore()
    db = SqliteRelationalStore()
    return SqlCheckpointStore(db), SqlInterruptStore(db)


def test_both_implementations_are_prunable(stores) -> None:
    checkpoints, _ = stores
    assert isinstance(checkpoints, PrunableCheckpointStore)


def test_keeps_latest_n_versions(stores) -> None:
    checkpoints, _ = stores
    fill(checkpoints, "t1", 15)

    removed = checkpoints.prune(keep_per_thread=10)

    assert removed == 5
    assert [item.version for item in checkpoints.history("t1")] == list(range(6, 16))
    # 最新的一版必须还在，否则恢复能力没了
    assert checkpoints.latest("t1").version == 15


def test_under_limit_is_untouched(stores) -> None:
    checkpoints, _ = stores
    fill(checkpoints, "t1", 3)
    assert checkpoints.prune(keep_per_thread=10) == 0
    assert len(checkpoints.history("t1")) == 3


def test_threads_are_independent(stores) -> None:
    checkpoints, _ = stores
    fill(checkpoints, "a", 12)
    fill(checkpoints, "b", 2)

    removed = checkpoints.prune(keep_per_thread=5)

    assert removed == 7          # 只有 a 超了
    assert len(checkpoints.history("a")) == 5
    assert len(checkpoints.history("b")) == 2


def test_protected_versions_survive(stores) -> None:
    """protected 命中的版本即使很旧也不删。"""
    checkpoints, _ = stores
    fill(checkpoints, "t1", 15)

    def protected(thread: str, version: int) -> bool:
        return thread == "t1" and version == 2

    removed = checkpoints.prune(keep_per_thread=10, protected=protected)

    assert removed == 4                              # 原本要删 1..5，2 被保下来
    kept = [item.version for item in checkpoints.history("t1")]
    assert 2 in kept
    assert 1 not in kept


def test_keep_zero_is_rejected(stores) -> None:
    checkpoints, _ = stores
    with pytest.raises(ValueError, match="至少为 1"):
        checkpoints.prune(keep_per_thread=0)


def test_prune_with_interrupts_protects_pending_version(stores) -> None:
    """**最关键的一条**：待审批中断引用的检查点不能被清掉。

    没有这条保护，清理一跑，用户点「同意」就变成「查不到检查点」——
    而那条审批本身完全正常。
    """
    checkpoints, interrupts = stores
    fill(checkpoints, "t1", 15)
    # v2 上挂一条待审批（早就超出保留窗口了）
    interrupts.create(
        PendingInterrupt(
            approval_id="a-1",
            thread_id="t1",
            checkpoint_version=2,
            node_id="review",
        )
    )

    removed = prune_with_interrupts(checkpoints, interrupts, keep_per_thread=10)

    assert removed == 4
    kept = [item.version for item in checkpoints.history("t1")]
    assert 2 in kept, "待审批的检查点被删了，恢复时会失败"
    # 而且真的能按审批记录读回来
    assert checkpoints.load("t1", 2).version == 2


def test_prune_with_interrupts_ignores_resolved(stores) -> None:
    """已处理的审批不再受保护——保护的是「还能恢复」的那些。"""
    checkpoints, interrupts = stores
    fill(checkpoints, "t1", 15)
    interrupts.create(
        PendingInterrupt(
            approval_id="a-1", thread_id="t1", checkpoint_version=2, node_id="review"
        )
    )
    interrupts.resolve("a-1", InterruptStatus.APPROVED, by="alice")

    removed = prune_with_interrupts(checkpoints, interrupts, keep_per_thread=10)

    assert removed == 5
    assert 2 not in [item.version for item in checkpoints.history("t1")]


def test_prune_with_interrupts_keeps_multiple_pending(stores) -> None:
    checkpoints, interrupts = stores
    fill(checkpoints, "t1", 15)
    fill(checkpoints, "t2", 15)
    interrupts.create(
        PendingInterrupt(approval_id="a-1", thread_id="t1", checkpoint_version=1, node_id="x")
    )
    interrupts.create(
        PendingInterrupt(approval_id="a-2", thread_id="t2", checkpoint_version=3, node_id="y")
    )

    removed = prune_with_interrupts(checkpoints, interrupts, keep_per_thread=10)

    assert removed == 8                       # 每个线程 5 个，各保 1 个
    assert 1 in [item.version for item in checkpoints.history("t1")]
    assert 3 in [item.version for item in checkpoints.history("t2")]


def test_empty_store_is_noop(stores) -> None:
    checkpoints, interrupts = stores
    assert prune_with_interrupts(checkpoints, interrupts, keep_per_thread=10) == 0
