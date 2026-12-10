"""检查点与审批的异步存储。

重点不是「能不能 await」，而是两件事：

- 语义必须与同步版逐条一致（同一批操作，两套 store 结果相同）——否则宿主从
  ``Engine`` 换到 ``AsyncEngine`` 会悄悄改变行为；
- 冲突处理不能因为改成异步就退化：重复版本号仍要报错、审批仍要防止抢批。
"""

from __future__ import annotations

import pytest

from apexpilot.agentkit.checkpoint import (
    AlreadyResolvedError,
    AlreadyResumedError,
    AsyncCheckpointStore,
    AsyncInterruptStore,
    AsyncMemoryCheckpointStore,
    AsyncMemoryInterruptStore,
    AsyncPrunableCheckpointStore,
    AsyncSqlCheckpointStore,
    AsyncSqlInterruptStore,
    Checkpoint,
    CheckpointError,
    InterruptStatus,
    MissingCheckpointError,
    PendingInterrupt,
    UnknownApprovalError,
    UnknownThreadError,
    new_approval_id,
)
from sqlite_support import AsyncSqliteRelationalStore


def checkpoint(thread_id: str = "t1", version: int = 1, node: str = "approve") -> Checkpoint:
    return Checkpoint(
        thread_id=thread_id,
        version=version,
        stack=({"graph_id": "g", "node_id": node, "path": [node]},),
        state={"x": version},
        created_at=f"2026-01-01T00:00:0{version}Z",
        event_offset=version * 10,
    )


def interrupt(approval_id: str = "a1", thread_id: str = "t1") -> PendingInterrupt:
    return PendingInterrupt(
        approval_id=approval_id,
        thread_id=thread_id,
        checkpoint_version=1,
        node_id="approve",
        request="approve_plan",
        payload={"plan": "x"},
        status=InterruptStatus.PENDING,
    )


async def _sql_stores() -> tuple[AsyncSqlCheckpointStore, AsyncSqlInterruptStore]:
    db = await AsyncSqliteRelationalStore.open()
    return AsyncSqlCheckpointStore(db), AsyncSqlInterruptStore(db)


def test_memory_stores_satisfy_protocols():
    assert isinstance(AsyncMemoryCheckpointStore(), AsyncCheckpointStore)
    assert isinstance(AsyncMemoryCheckpointStore(), AsyncPrunableCheckpointStore)
    assert isinstance(AsyncMemoryInterruptStore(), AsyncInterruptStore)


async def test_memory_store_save_load_latest():
    store = AsyncMemoryCheckpointStore()
    await store.save(checkpoint(version=1))
    await store.save(checkpoint(version=2))

    assert (await store.load("t1", 1)).version == 1
    assert (await store.latest("t1")).version == 2
    assert [c.version for c in store.history("t1")] == [1, 2]
    with pytest.raises(MissingCheckpointError):
        await store.load("t1", 9)
    with pytest.raises(UnknownThreadError):
        await store.latest("nope")


async def test_memory_store_rejects_duplicate_version():
    store = AsyncMemoryCheckpointStore()
    await store.save(checkpoint(version=1))
    with pytest.raises(CheckpointError):
        await store.save(checkpoint(version=1))


async def test_sql_store_roundtrip_matches_memory():
    memory = AsyncMemoryCheckpointStore()
    sql, _ = await _sql_stores()

    for version in (1, 2, 3):
        await memory.save(checkpoint(version=version))
        await sql.save(checkpoint(version=version))

    for version in (1, 2, 3):
        a = await memory.load("t1", version)
        b = await sql.load("t1", version)
        assert (a.version, a.state, a.event_offset) == (b.version, b.state, b.event_offset)
        assert [dict(f) for f in a.stack] == [dict(f) for f in b.stack]

    assert (await memory.latest("t1")).version == (await sql.latest("t1")).version


async def test_sql_store_rejects_duplicate_version():
    sql, _ = await _sql_stores()
    await sql.save(checkpoint(version=1))
    with pytest.raises(CheckpointError):
        await sql.save(checkpoint(version=1))


async def test_sql_store_missing_and_unknown_thread():
    sql, _ = await _sql_stores()
    with pytest.raises(MissingCheckpointError):
        await sql.load("t1", 1)
    with pytest.raises(UnknownThreadError):
        await sql.latest("t1")


async def test_sql_prune_keeps_recent_versions():
    sql, _ = await _sql_stores()
    for version in range(1, 6):
        await sql.save(checkpoint(version=version))

    removed = await sql.prune(keep_per_thread=2)

    assert removed == 3
    assert [c.version for c in await sql.history("t1")] == [4, 5]


async def test_sql_prune_honours_protected():
    sql, _ = await _sql_stores()
    for version in range(1, 5):
        await sql.save(checkpoint(version=version))

    removed = await sql.prune(keep_per_thread=1, protected=lambda tid, ver: ver == 1)

    assert removed == 2
    assert [c.version for c in await sql.history("t1")] == [1, 4]


async def test_sql_prune_rejects_zero_keep():
    sql, _ = await _sql_stores()
    with pytest.raises(ValueError):
        await sql.prune(keep_per_thread=0)


async def test_memory_interrupt_lifecycle():
    store = AsyncMemoryInterruptStore()
    await store.create(interrupt())

    assert (await store.get("a1")).status is InterruptStatus.PENDING
    assert [r.approval_id for r in await store.pending("t1")] == ["a1"]

    resolved = await store.resolve("a1", InterruptStatus.APPROVED, by="u1", reason="ok")
    assert resolved.status is InterruptStatus.APPROVED
    assert resolved.resolved_by == "u1"
    assert await store.pending() == ()

    with pytest.raises(AlreadyResolvedError):
        await store.resolve("a1", InterruptStatus.REJECTED, by="u2")


async def test_sql_interrupt_lifecycle_matches_memory():
    _, sql = await _sql_stores()
    await sql.create(interrupt())

    assert (await sql.get("a1")).payload == {"plan": "x"}
    assert [r.approval_id for r in await sql.pending("t1")] == ["a1"]

    resolved = await sql.resolve("a1", InterruptStatus.APPROVED, by="u1", reason="ok")
    assert resolved.status is InterruptStatus.APPROVED
    assert resolved.reason == "ok"

    with pytest.raises(AlreadyResolvedError):
        await sql.resolve("a1", InterruptStatus.REJECTED, by="u2")


async def test_sql_interrupt_rejects_duplicate_and_unknown():
    _, sql = await _sql_stores()
    await sql.create(interrupt())
    with pytest.raises(CheckpointError):
        await sql.create(interrupt())
    with pytest.raises(UnknownApprovalError):
        await sql.get("missing")


async def test_mark_resumed_consumes_once():
    store = AsyncMemoryInterruptStore()
    record = interrupt(approval_id=new_approval_id())
    await store.create(record)

    first = await store.mark_resumed(record.approval_id)
    assert first.resumed_at

    with pytest.raises(AlreadyResumedError):
        await store.mark_resumed(record.approval_id)


async def test_sql_mark_resumed_consumes_once():
    _, sql = await _sql_stores()
    record = interrupt(approval_id="a9")
    await sql.create(record)

    first = await sql.mark_resumed("a9")
    assert first.resumed_at

    with pytest.raises(AlreadyResumedError):
        await sql.mark_resumed("a9")


# ------------------------------------------------------------------ 引擎侧接线
def _spec(*node_ids: str):
    from apexpilot.kernel import EdgeSpec, GraphSpec, NodeSpec

    return GraphSpec(
        id="g",
        nodes=tuple(NodeSpec(id=n, type=n) for n in node_ids),
        edges=tuple(EdgeSpec(source=s, target=t) for s, t in zip(node_ids, node_ids[1:])),
        entry=node_ids[0],
    )


def _engine(**stores):
    from apexpilot.agentkit.engine import AsyncEngine, NodeRegistry, RouterRegistry
    from apexpilot.kernel import NodeDecl

    registry = NodeRegistry(app_id="test.async_ckpt")
    registry.register(NodeDecl(type="a", versions=(1,)), lambda config, state: {"x": 1})
    return AsyncEngine(_spec("a"), registry, RouterRegistry(), **stores)


def test_async_engine_accepts_async_stores():
    engine = _engine(
        checkpoints=AsyncMemoryCheckpointStore(),
        interrupts=AsyncMemoryInterruptStore(),
    )
    assert engine is not None


def test_async_engine_rejects_sync_stores():
    from apexpilot.agentkit.checkpoint import MemoryCheckpointStore, MemoryInterruptStore
    from apexpilot.agentkit.engine.errors import EngineError

    with pytest.raises(EngineError):
        _engine(checkpoints=MemoryCheckpointStore(), interrupts=MemoryInterruptStore())


async def test_async_engine_writes_checkpoints_to_async_store():
    store = AsyncMemoryCheckpointStore()
    engine = _engine(
        checkpoints=store, interrupts=AsyncMemoryInterruptStore(), node_checkpoints=True
    )

    await engine.arun({"seed": 1})

    latest = await store.latest(engine.thread_id)
    assert latest.version >= 1
    assert latest.state
