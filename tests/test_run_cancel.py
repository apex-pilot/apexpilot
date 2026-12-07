"""执行取消（Q-19）。

三条门禁断言：
1. 取消后运行状态**在若干步内**变 ``cancelled``（节点边界或节点内协作点）；
2. 已产出的检查点**保留**，且不产生"半个节点"的状态；
3. 重复取消**幂等**（返回第一次那条，不报错、不改写原因）。

另外守两条容易被写坏的语义：
- **没有 control store 就没有取消能力**（不假装支持——同进程事件在多副本下必然失效）；
- 审计失败**不影响取消**（一个审计表写不进去，不该让"用户点取消"失败）。
"""

from __future__ import annotations

import time
from typing import Any, Dict, List

import pytest

from apexpilot.agentkit.checkpoint import MemoryCheckpointStore, MemoryInterruptStore
from apexpilot.agentkit.engine import (
    CANCEL,
    Engine,
    MemoryRunControlStore,
    NodeRegistry,
    RouterRegistry,
    RunControlStore,
    RunState,
    check_cancelled,
    current_cancel_request,
)
from apexpilot.kernel import EdgeSpec, GraphSpec, NodeDecl, NodeSpec
from apexpilot.kernel.audit import AuditEvent


def graph(*nodes: str, edges: list[tuple[str, str]] | None = None) -> GraphSpec:
    return GraphSpec(
        id="g",
        nodes=tuple(NodeSpec(id=name, type=name) for name in nodes),
        edges=tuple(EdgeSpec(source=s, target=t, router=None) for s, t in (edges or [])),
        entry=nodes[0],
    )


def registries(**impls: Any) -> tuple[NodeRegistry, RouterRegistry]:
    registry = NodeRegistry(app_id="test.cancel")
    for node_type, fn in impls.items():
        registry.register(NodeDecl(type=node_type, versions=(1,)), fn)
    return registry, RouterRegistry()


class CollectingSink:
    def __init__(self) -> None:
        self.events: List[AuditEvent] = []

    def write(self, event: AuditEvent) -> None:
        self.events.append(event)


class CollectingEvents:
    def __init__(self) -> None:
        self.events: List[tuple[str, Dict[str, Any]]] = []

    def __call__(self, event_type: str, payload: Dict[str, Any], checkpoint: Any = None) -> None:
        self.events.append((event_type, payload))

    def of(self, event_type: str) -> List[Dict[str, Any]]:
        return [payload for kind, payload in self.events if kind == event_type]


# ---------------------------------------------------------------- 门禁 1：能停下来


def test_cancel_at_node_boundary_stops_before_next_node() -> None:
    """节点 a 里登记取消：a 跑完，b 一步都不跑。"""
    control = MemoryRunControlStore()
    store: Dict[str, Any] = {}

    def node_a(cfg, state):
        control.request_cancel("run-1", reason="用户点了取消")
        return {"a_done": True}

    def node_b(cfg, state):  # pragma: no cover - 必须一次都不执行
        store["b_ran"] = True
        return {"b_done": True}

    nodes, routers = registries(a=node_a, b=node_b)
    engine = Engine(graph("a", "b", edges=[("a", "b")]), nodes, routers, control=control)

    result = engine.run(run_id="run-1")

    assert result.status == "cancelled"
    assert result.cancel is not None
    assert result.cancel.reason == "用户点了取消"
    assert result.path == ("a",)  # b 没被记录为"执行过"
    assert result.state == {"a_done": True}  # 干净的节点状态，没有半个 b
    assert "b_ran" not in store
    assert control.state("run-1") is RunState.CANCELLED


def test_cancel_inside_node_via_check_cancelled() -> None:
    """节点内协作点：取消在**节点开始之后**到达也能立刻看到。

    这是曾经写错过的地方：上下文里若放的是"节点开始时的快照"，节点中途到达的取消
    就看不见，于是"点了取消还在跑"。现在 check 每次都真的问一次 store。
    """
    control = MemoryRunControlStore()

    def node_a(cfg, state):
        control.request_cancel("run-2", reason="节点跑到一半被取消")
        check_cancelled()  # 立刻抛，节点不产出任何东西
        return {"never": True}  # pragma: no cover

    nodes, routers = registries(a=node_a)
    engine = Engine(graph("a"), nodes, routers, control=control)

    result = engine.run(run_id="run-2")

    assert result.status == "cancelled"
    assert result.state == {}  # 没有半成品
    assert result.path == ("a",)  # 但 a 确实开始过（诚实）


def test_current_cancel_request_is_visible_inside_node() -> None:
    """节点能"看一眼再决定要不要继续干重活"，而不是只能靠异常。"""
    control = MemoryRunControlStore()
    seen: Dict[str, Any] = {}

    def node_a(cfg, state):
        request = current_cancel_request()
        seen["run_id"] = getattr(request, "run_id", None)
        control.request_cancel("run-3", reason="提前退出")
        return {"checked": True}

    nodes, routers = registries(a=node_a)
    engine = Engine(graph("a"), nodes, routers, control=control)
    engine.run(run_id="run-3")

    # 节点开始时还没人取消；节点内登记之后，下一次 check 才会看到
    assert seen["run_id"] is None
    assert control.state("run-3") is RunState.CANCELLED


def test_deadline_becomes_cancel_at_boundary() -> None:
    """软超时：不打断正在跑的节点，在下一个边界转成取消。"""
    control = MemoryRunControlStore()

    def slow(cfg, state):
        time.sleep(0.05)
        return {"slow": True}

    def never(cfg, state):  # pragma: no cover - 不该执行
        return {"never": True}

    nodes, routers = registries(slow=slow, never=never)
    engine = Engine(
        graph("slow", "never", edges=[("slow", "never")]), nodes, routers, control=control
    )

    result = engine.run(run_id="run-4", deadline=0.01)

    assert result.status == "cancelled"
    assert result.cancel is not None
    assert result.cancel.requested_by == "deadline"
    assert "deadline" in result.cancel.reason
    assert result.path == ("slow",)  # 正在跑的节点让它跑完，这是刻意的


# ---------------------------------------------------------------- 门禁 2：检查点保留


def test_checkpoint_survives_cancel_and_has_no_half_node() -> None:
    """取消返回的是**最后一次落盘**的检查点：b 的 node_start 快照，状态是 a 之后。"""
    control = MemoryRunControlStore()
    checkpoints = MemoryCheckpointStore()
    interrupts = MemoryInterruptStore()

    def node_a(cfg, state):
        return {"a_done": True}

    def node_b(cfg, state):
        control.request_cancel("run-5", reason="b 里取消")
        return {"b_done": True}

    nodes, routers = registries(a=node_a, b=node_b)
    engine = Engine(
        graph("a", "b", edges=[("a", "b")]),
        nodes,
        routers,
        checkpoints=checkpoints,
        interrupts=interrupts,
        control=control,
        node_checkpoints=True,
        thread_id="thread-5",
    )

    result = engine.run(run_id="run-5")

    assert result.status == "cancelled"
    # 内存里 b 已经跑完了（没法在同步节点中间强杀），所以 state 里它有产出
    assert result.state == {"a_done": True, "b_done": True}

    checkpoint = result.checkpoint()
    # 但**落盘**的时间点在 b 开始之前，所以取消后恢复只重跑 b、a 不会重跑
    assert checkpoint["state"] == {"a_done": True}
    assert "b_done" not in checkpoint["state"]

    stored = checkpoints.latest("thread-5")
    assert dict(stored.state) == {"a_done": True}
    assert stored.stack[-1]["node_id"] == "b"


def test_finished_run_marks_state_finished() -> None:
    control = MemoryRunControlStore()
    nodes, routers = registries(a=lambda cfg, st: {"x": 1})
    engine = Engine(graph("a"), nodes, routers, control=control)

    result = engine.run(run_id="run-6")

    assert result.status == "done"
    assert control.state("run-6") is RunState.FINISHED


# ---------------------------------------------------------------- 门禁 3：幂等


def test_repeated_cancel_is_idempotent_and_keeps_first_reason() -> None:
    """连点两下、客户端重试都是正常操作：返回第一次那条，不覆盖原因。"""
    control = MemoryRunControlStore()

    first = control.request_cancel("run-7", reason="用户取消", requested_by="alice")
    second = control.request_cancel("run-7", reason="超时了", requested_by="deadline")

    assert first == second
    assert second.reason == "用户取消"
    assert second.requested_by == "alice"
    assert control.state("run-7") is RunState.CANCELLING


def test_cancel_twice_returns_same_result_shape() -> None:
    """对同一个 run 取消两次：两次结果都是 cancelled，不会第二次变成异常。"""
    control = MemoryRunControlStore()
    control.request_cancel("run-8", reason="先取消")

    nodes, routers = registries(a=lambda cfg, st: {"x": 1})
    engine = Engine(graph("a"), nodes, routers, control=control)

    first = engine.run(run_id="run-8")
    second = engine.run(run_id="run-8")

    assert first.status == second.status == "cancelled"
    assert first.cancel == second.cancel


# ---------------------------------------------------------------- 审计与事件


def test_cancel_writes_run_cancel_audit() -> None:
    """Q-25 的十个必发触发点之一：取消必须留痕（补偿决策靠它）。"""
    control = MemoryRunControlStore()
    sink = CollectingSink()
    control.request_cancel("run-9", reason="合规检查", requested_by="bob")

    nodes, routers = registries(a=lambda cfg, st: {"x": 1})
    engine = Engine(graph("a"), nodes, routers, control=control, audit_sink=sink)

    engine.run(run_id="run-9")

    assert len(sink.events) == 1
    event = sink.events[0]
    assert event.action == "run.cancel"
    assert event.actor.subject_id == "bob"
    assert event.actor.kind == "system"
    assert event.resource.type == "run"
    assert event.resource.id == "run-9"
    assert event.reason_code == "cancelled"
    assert event.extra["reason"] == "合规检查"


def test_audit_failure_does_not_block_cancel() -> None:
    """审计表写不进去，不该让"用户点取消"失败。"""

    class BrokenSink:
        def write(self, event: AuditEvent) -> None:
            raise RuntimeError("审计库连不上")

    control = MemoryRunControlStore()
    control.request_cancel("run-10", reason="x")

    nodes, routers = registries(a=lambda cfg, st: {"x": 1})
    engine = Engine(graph("a"), nodes, routers, control=control, audit_sink=BrokenSink())

    result = engine.run(run_id="run-10")

    assert result.status == "cancelled"


def test_cancel_emits_cancel_and_run_end_events() -> None:
    control = MemoryRunControlStore()
    control.request_cancel("run-11", reason="演示")
    events = CollectingEvents()

    nodes, routers = registries(a=lambda cfg, st: {"x": 1})
    engine = Engine(graph("a"), nodes, routers, control=control)

    engine.run(run_id="run-11", on_event=events)

    cancel_events = events.of(CANCEL)
    assert cancel_events and cancel_events[0]["run_id"] == "run-11"
    end_events = events.of("run_end")
    assert end_events[-1]["status"] == "cancelled"


# ---------------------------------------------------------------- 边界


def test_without_control_store_there_is_no_cancel() -> None:
    """不配 store 就没有取消能力——不假装支持（同进程事件多副本下必然失效）。"""
    nodes, routers = registries(a=lambda cfg, st: {"x": 1})
    engine = Engine(graph("a"), nodes, routers)

    result = engine.run(run_id="run-12")

    assert result.status == "done"
    assert result.cancel is None


def test_check_cancelled_is_noop_outside_cancelled_run() -> None:
    """没有取消请求时，协作点什么都不做（否则节点会被莫名其妙打断）。"""
    nodes, routers = registries(a=lambda cfg, st: (check_cancelled(), {"x": 1})[1])
    engine = Engine(graph("a"), nodes, routers)

    assert engine.run().status == "done"


def test_memory_store_satisfies_protocol() -> None:
    assert isinstance(MemoryRunControlStore(), RunControlStore)


def test_run_id_must_be_usable() -> None:
    """空 run_id 在登记时就报错，而不是留一条定位不到的取消记录。"""
    from apexpilot.agentkit.engine import RunControlError

    control = MemoryRunControlStore()
    with pytest.raises(RunControlError):
        control.request_cancel("   ")


def test_cancel_request_roundtrips_through_dict() -> None:
    """落 Redis / 关系库时要能 JSON 往返（跨进程契约）。"""
    from apexpilot.agentkit.engine import CancelRequest

    original = CancelRequest(run_id="r", reason="为什么不跑了", requested_by="carol")
    restored = CancelRequest.from_dict(original.to_dict())
    assert restored == original
