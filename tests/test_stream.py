"""事件流：可观察、可续推、可恢复。

每条用例对应规格 §9 的一行验收标准。这里固定的是「语义」，不是实现细节——
例如「恢复不重跑已完成节点」这条，断言的是节点函数被调用的次数，而不是
检查点里存了什么。
"""

from __future__ import annotations

import threading

import pytest

from apexpilot.agentkit.checkpoint import MemoryCheckpointStore, MemoryInterruptStore
from apexpilot.agentkit.engine import (
    Engine,
    FanOut,
    NodeExecutionError,
    NodeInterrupt,
    NodeRegistry,
    RouterRegistry,
)
from apexpilot.agentkit.stream import (
    FANOUT,
    INTERRUPT,
    NODE_END,
    NODE_ERROR,
    NODE_START,
    RUN_END,
    RUN_START,
    ExecutionStore,
    InvalidLastEventIdError,
    MemoryExecutionStore,
    StreamError,
    StreamEvent,
    astream,
    parse_last_event_id,
    start,
)
from apexpilot.kernel import EdgeSpec, GraphSpec, NodeDecl, NodeSpec


def build(
    nodes: list[str],
    edges: list[tuple[str, str, str | None]],
    graph_id: str = "g",
    entry: str = "a",
) -> GraphSpec:
    return GraphSpec(
        id=graph_id,
        nodes=tuple(NodeSpec(id=n, type=n) for n in nodes),
        edges=tuple(EdgeSpec(source=s, target=t, router=r) for s, t, r in edges),
        entry=entry,
    )


def make(
    handlers: dict[str, object],
    edges: list[tuple[str, str, str | None]] | None = None,
    *,
    thread_id: str = "t1",
) -> tuple[Engine, MemoryExecutionStore, MemoryCheckpointStore, MemoryInterruptStore]:
    """建一个开了节点级检查点的引擎，事件存储与检查点存储同源。"""
    names = list(handlers)
    edge_list = (
        edges
        if edges is not None
        else [(names[index], names[index + 1], None) for index in range(len(names) - 1)]
    )
    graph = build(names, edge_list, entry=names[0])
    nodes = NodeRegistry(app_id="stream.test")
    for name, fn in handlers.items():
        nodes.register(NodeDecl(name, (1,)), fn)  # type: ignore[arg-type]
    checkpoints, interrupts = MemoryCheckpointStore(), MemoryInterruptStore()
    store = MemoryExecutionStore(checkpoints)
    engine = Engine(
        graph,
        nodes,
        RouterRegistry(),
        checkpoints=checkpoints,
        interrupts=interrupts,
        thread_id=thread_id,
        node_checkpoints=True,
    )
    return engine, store, checkpoints, interrupts


def collect(handle) -> list[StreamEvent]:  # noqa: ANN001 - 测试辅助
    return list(handle.subscribe())


# ------------------------------------------------------------------ 1 事件顺序
def test_linear_run_emits_paired_events() -> None:
    engine, store, _cps, _ips = make(
        {"a": lambda cfg, st: {"x": 1}, "b": lambda cfg, st: {"y": 2}}
    )
    events = collect(start(engine, {}, store=store))

    assert [e.type for e in events] == [
        RUN_START,
        NODE_START,
        NODE_END,
        NODE_START,
        NODE_END,
        RUN_END,
    ]
    # offset 连续递增，续推才有意义
    assert [e.offset for e in events] == list(range(len(events)))


# ------------------------------------------------------------------ 2 并发扇出
def test_fanout_emits_every_branch() -> None:
    def fan(cfg, st):
        return FanOut(("x", "y"))

    engine, store, _cps, _ips = make(
        {"a": fan, "x": lambda cfg, st: {"x": 1}, "y": lambda cfg, st: {"y": 2}},
        [("a", "x", None), ("a", "y", None)],
    )
    events = collect(start(engine, {}, store=store))
    types = [e.type for e in events]

    assert types.count(FANOUT) == 1
    fanout_event = next(e for e in events if e.type == FANOUT)
    assert set(fanout_event.payload["branches"]) == {"x", "y"}
    # 分支的节点事件不能丢
    node_ids = [e.payload["node_id"] for e in events if e.type == NODE_END]
    assert "x" in node_ids
    assert "y" in node_ids


# ------------------------------------------------------------------ 3 中断
def test_interrupt_event_carries_approval_and_version() -> None:
    def approve(cfg, st):
        if not st.get("__approval__"):
            raise NodeInterrupt("等审批", {"amount": 100})
        return {"ok": True}

    engine, store, cps, ips = make({"a": lambda cfg, st: {"n": 1}, "b": approve})
    handle = start(engine, {}, store=store)
    result = handle.result(5)

    assert result.status == "interrupted"
    interrupt_event = next(e for e in collect(handle) if e.type == INTERRUPT)
    assert interrupt_event.payload["approval_id"] == result.approval_id
    # 中断时也落了检查点，版本要对得上
    version = interrupt_event.payload["checkpoint_version"]
    assert cps.load("t1", version).interrupt_node == "b"


# ------------------------------------------------------------------ 4 节点抛错
def test_node_error_event_keeps_original_semantics() -> None:
    def boom(cfg, st):
        raise ValueError("算不出来")

    engine, store, _cps, _ips = make({"a": boom})
    handle = start(engine, {}, store=store)

    with pytest.raises(NodeExecutionError):
        handle.result(5)

    events = collect(handle)
    error_event = next(e for e in events if e.type == NODE_ERROR)
    assert error_event.payload["error_type"] == "ValueError"
    assert "算不出来" in error_event.payload["message"]


# ------------------------------------------------------------------ 5 续推不重复
def test_resume_from_last_event_id_does_not_repeat() -> None:
    engine, store, _cps, _ips = make(
        {"a": lambda cfg, st: {"x": 1}, "b": lambda cfg, st: {"y": 2}}
    )
    handle = start(engine, {}, store=store)
    handle.result(5)

    all_events = collect(handle)
    cut = all_events[2]

    resumed = list(handle.subscribe(last_event_id=cut.last_event_id))

    assert resumed[0].offset == cut.offset + 1, "重连后第一条必须是断点之后那条"
    assert len(resumed) == len(all_events) - 3


# ------------------------------------------------------------------ 6 续推不丢
def test_events_produced_while_disconnected_are_not_lost() -> None:
    gate = threading.Event()

    def slow(cfg, st):
        gate.wait(timeout=5)
        return {"slow": True}

    engine, store, _cps, _ips = make({"a": slow, "b": lambda cfg, st: {"done": True}})
    handle = start(engine, {}, store=store)

    # 只读到第一条就「断开」
    session = handle.subscribe()
    first = next(iter(session))
    assert first.type == RUN_START

    gate.set()  # 断开期间执行继续
    handle.result(5)

    # 带断点重连：断开期间产生的事件全部收到
    tail = list(handle.subscribe(last_event_id=first.last_event_id))
    assert [e.type for e in tail][-1] == RUN_END
    assert any(e.type == NODE_START for e in tail)


# ------------------------------------------------------------------ 7 一致性对账
def test_node_start_version_is_persisted_with_matching_offset() -> None:
    engine, store, cps, _ips = make(
        {"a": lambda cfg, st: {"x": 1}, "b": lambda cfg, st: {"y": 2}}
    )
    handle = start(engine, {}, store=store)
    handle.result(5)

    starts = [e for e in collect(handle) if e.type == NODE_START]
    assert len(starts) == 2
    for event in starts:
        version = event.payload["checkpoint_version"]
        checkpoint = cps.load("t1", version)
        # 事件与检查点是同一次写入：offset 必须相等
        assert checkpoint.event_offset == event.offset
        # 检查点记录的栈顶，就是这条事件说要执行的那个节点
        assert checkpoint.stack[-1]["node_id"] == event.payload["node_id"]


# ------------------------------------------------------------------ 8 恢复不重跑
def test_recovery_does_not_rerun_completed_nodes() -> None:
    calls: list[str] = []

    def a(cfg, st):
        calls.append("a")
        return {"x": 1}

    def b(cfg, st):
        calls.append("b")
        return {"y": 2}

    engine, store, cps, _ips = make({"a": a, "b": b})
    handle = start(engine, {}, store=store)
    handle.result(5)
    assert calls == ["a", "b"]

    # 模拟「进程崩在最后一个节点上」：只剩存储里的最新检查点
    latest = cps.latest("t1")
    assert latest.stack[-1]["node_id"] == "b"

    engine.run(resume={"stack": [dict(f) for f in latest.stack], "state": dict(latest.state)})

    # 已完成的 a 不重跑；栈顶那个没确认完成的 b 重跑一次
    assert calls == ["a", "b", "b"]
    assert calls.count("a") == 1


# ------------------------------------------------------------------ 9 订阅者全断
def test_execution_completes_without_any_subscriber() -> None:
    gate = threading.Event()

    def slow(cfg, st):
        gate.wait(timeout=5)
        return {"ok": True}

    engine, store, _cps, _ips = make({"a": slow})
    handle = start(engine, {}, store=store)

    # 一个订阅者都不建，直接等结果
    gate.set()
    result = handle.result(5)
    assert result.status == "done"
    assert result.state["ok"] is True


# ------------------------------------------------------------------ 10 多订阅者
def test_multiple_sessions_have_independent_cursors() -> None:
    engine, store, _cps, _ips = make({"a": lambda cfg, st: {"x": 1}})
    handle = start(engine, {}, store=store)
    handle.result(5)

    from_head = collect(handle)
    from_middle = list(handle.subscribe(last_event_id="1"))

    assert from_head[0].offset == 0
    assert from_middle[0].offset == 2
    assert len(from_middle) == len(from_head) - 2


# ------------------------------------------------------------------ 11 sink 故障
def test_failing_sink_does_not_break_execution() -> None:
    engine, _store, _cps, _ips = make({"a": lambda cfg, st: {"x": 1}})

    def broken(event_type, payload, checkpoint=None):  # noqa: ANN001
        raise RuntimeError("订阅者炸了")

    result = engine.run({}, on_event=broken)

    assert result.status == "done"
    assert result.state["x"] == 1


# ------------------------------------------------------------------ 12 astream
async def test_astream_consumes_same_events() -> None:
    engine, store, _cps, _ips = make({"a": lambda cfg, st: {"x": 1}})
    handle = start(engine, {}, store=store)

    events = [event async for event in astream(handle)]

    assert events[0].type == RUN_START
    assert events[-1].type == RUN_END
    assert [e.offset for e in events] == list(range(len(events)))


# ------------------------------------------------------------------ 13 分页
def test_read_since_paginates() -> None:
    engine, store, _cps, _ips = make({"a": lambda cfg, st: {"x": 1}})
    handle = start(engine, {}, store=store)
    handle.result(5)

    total = store.latest_offset("t1") + 1
    seen: list[int] = []
    cursor = -1
    while True:
        batch = store.read_since("t1", cursor, 2)
        if not batch:
            break
        for offset, _event in batch:
            seen.append(offset)
            cursor = offset

    assert seen == list(range(total))


# ------------------------------------------------------------------ 边界
@pytest.mark.parametrize("raw", ["abc", "", "-2", 1.5, True])
def test_invalid_last_event_id_rejected(raw: object) -> None:
    with pytest.raises(InvalidLastEventIdError):
        parse_last_event_id(raw)  # type: ignore[arg-type]


@pytest.mark.parametrize(("raw", "expected"), [(None, -1), ("0", 0), ("42", 42), (-1, -1), (7, 7)])
def test_last_event_id_parsing(raw: object, expected: int) -> None:
    assert parse_last_event_id(raw) == expected  # type: ignore[arg-type]


def test_start_rejects_engine_without_node_checkpoints() -> None:
    graph = build(["a"], [])
    nodes = NodeRegistry(app_id="stream.test")
    nodes.register(NodeDecl("a", (1,)), lambda cfg, st: {})
    checkpoints, interrupts = MemoryCheckpointStore(), MemoryInterruptStore()
    engine = Engine(
        graph,
        nodes,
        RouterRegistry(),
        checkpoints=checkpoints,
        interrupts=interrupts,
        node_checkpoints=False,
    )

    with pytest.raises(StreamError, match="node_checkpoints"):
        start(engine, {}, store=MemoryExecutionStore(checkpoints))


def test_start_rejects_store_from_another_checkpoint_store() -> None:
    engine, _store, _cps, _ips = make({"a": lambda cfg, st: {}})
    foreign = MemoryExecutionStore(MemoryCheckpointStore())

    with pytest.raises(StreamError, match="同一个 CheckpointStore"):
        start(engine, {}, store=foreign)


def test_memory_store_satisfies_protocol() -> None:
    assert isinstance(MemoryExecutionStore(MemoryCheckpointStore()), ExecutionStore)
