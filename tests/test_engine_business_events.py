"""引擎侧的「业务事件」通道。

引擎自己只发 9 种生命周期事件（run_start / node_end / …），业务事件
（tool_started / llm_call / view …）由节点与工具通过 ``emit()`` 发。锁住：

1. ``run()`` 期间 sink 在上下文里，节点里 ``emit`` 直接可用；
2. 没配 sink 时 ``emit`` 返回 -1 且不抛；
3. sink 抛异常时执行照常跑完（观察者故障不该毁掉业务）；
4. 执行结束上下文复位，不泄漏到下一次执行。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from apexpilot.agentkit.engine import (
    Engine,
    NodeRegistry,
    RouterRegistry,
)
from apexpilot.agentkit.engine.events import (
    current_event_sink,
    emit,
    event_scope,
)
from apexpilot.kernel import EdgeSpec, GraphSpec, NodeDecl, NodeSpec


def build(nodes: list[str], edges: list[tuple[str, str, str | None]]) -> GraphSpec:
    return GraphSpec(
        id="g",
        nodes=tuple(NodeSpec(id=n, type=n) for n in nodes),
        edges=tuple(EdgeSpec(source=s, target=t, router=r) for s, t, r in edges),
        entry=nodes[0],
    )


def registries(**impls):
    registry = NodeRegistry(app_id="test.business_events")
    for node_type, fn in impls.items():
        registry.register(NodeDecl(type=node_type, versions=(1,)), fn)
    return registry, RouterRegistry()


@dataclass
class _Events:
    """记录 sink 收到的事件；offset 自增模拟存储层。"""

    items: list[tuple[str, dict]] = field(default_factory=list)

    def __call__(self, event_type, payload, checkpoint=None) -> int:
        self.items.append((event_type, dict(payload)))
        return len(self.items) - 1


class TestBusinessEvents:
    def test_node_can_emit_business_event(self) -> None:
        def _a(cfg, st):
            emit("tool_started", {"tool": "read_file"})
            return {"x": 1}

        nodes, routers = registries(a=_a)
        events = _Events()

        result = Engine(build(["a"], []), nodes, routers).run(on_event=events)

        assert result.status == "done"
        assert ("tool_started", {"tool": "read_file"}) in events.items

    def test_emit_returns_sink_offset(self) -> None:
        """emit 的返回值就是 sink 给的 offset —— 宿主靠它对账/续推。

        不假设具体数值：引擎自己也会发 run_start / node_start 等事件，
        业务事件排在第几条取决于此。只验证「返回值等于它自己在事件流里的位置」。
        """
        offsets: list[int] = []
        events = _Events()

        def _a(cfg, st):
            offsets.append(emit("custom.event", {"n": 1}))
            return {}

        nodes, routers = registries(a=_a)
        Engine(build(["a"], []), nodes, routers).run(on_event=events)

        assert len(offsets) == 1
        idx = next(i for i, (t, _) in enumerate(events.items) if t == "custom.event")
        assert offsets[0] == idx, "emit 要把 sink 的 offset 原样返回"

    def test_no_sink_returns_minus_one(self) -> None:
        offsets: list[int] = []

        def _a(cfg, st):
            offsets.append(emit("custom.event", {}))
            return {}

        nodes, routers = registries(a=_a)
        result = Engine(build(["a"], []), nodes, routers).run()  # 不传 on_event

        assert result.status == "done"
        assert offsets == [-1]

    def test_sink_failure_does_not_break_execution(self) -> None:
        def _bad_sink(event_type, payload, checkpoint=None):
            raise RuntimeError("通道挂了")

        def _a(cfg, st):
            emit("tool_started", {})
            return {"x": 1}

        nodes, routers = registries(a=_a, b=lambda cfg, st: {"x": st["x"] + 1})
        result = Engine(
            build(["a", "b"], [("a", "b", None)]), nodes, routers
        ).run(on_event=_bad_sink)

        assert result.status == "done"
        assert result.state == {"x": 2}, "sink 抛异常不能中断业务执行"

    def test_scope_resets_after_run(self) -> None:
        nodes, routers = registries(a=lambda cfg, st: {})
        Engine(build(["a"], []), nodes, routers).run(on_event=_Events())

        assert current_event_sink() is None, "执行结束必须复位，否则事件会泄漏到下一次执行"

    def test_event_scope_usable_without_engine(self) -> None:
        """宿主自己写循环（不经引擎）时，用它把 sink 放进上下文。"""
        events = _Events()
        with event_scope(events):
            emit("custom.event", {"n": 2})
        assert events.items == [("custom.event", {"n": 2})]
        assert current_event_sink() is None
