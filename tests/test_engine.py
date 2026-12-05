"""执行引擎：语义与装配校验。

这些用例是 spike/t15 里 25 项验证的**正式版**——spike 证明「能做到」，
这里固定「就是这么做的」。
"""

from __future__ import annotations

import json
import operator
from dataclasses import dataclass

import pytest

from apexpilot.agentkit.engine import (
    Command,
    Engine,
    EngineError,
    FanOut,
    LoopDetectedError,
    NodeExecutionError,
    NodeInterrupt,
    NodeRegistry,
    NodeVersionError,
    NoRouteError,
    RouterRegistry,
    Send,
    SendBatch,
    UnknownNodeTypeError,
    UnknownRouterError,
    UnsupportedConfigError,
)
from apexpilot.kernel import EdgeSpec, GraphSpec, NodeDecl, NodeSpec


@dataclass(frozen=True)
class LookupConfig:
    """模块级定义：``get_type_hints`` 解析不到局部作用域里的类。"""

    order_id: str
    limit: int = 10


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


def registries(**impls):
    registry = NodeRegistry(app_id="test.module")
    for node_type, fn in impls.items():
        registry.register(NodeDecl(type=node_type, versions=(1,)), fn)
    return registry, RouterRegistry()


# ---------------------------------------------------------------- 基本执行
def test_linear_graph_runs_in_order() -> None:
    nodes, routers = registries(
        a=lambda cfg, st: {"x": 1},
        b=lambda cfg, st: {"x": st["x"] * 2},
    )
    engine = Engine(build(["a", "b"], [("a", "b", None)]), nodes, routers)

    result = engine.run()

    assert result.status == "done"
    assert result.state == {"x": 2}
    assert result.path == ("a", "b")
    assert result.steps == 2


def test_conditional_routing_uses_registered_function() -> None:
    nodes, routers = registries(
        a=lambda cfg, st: {"score": 80},
        high=lambda cfg, st: {"grade": "A"},
        low=lambda cfg, st: {"grade": "B"},
    )
    routers.register("is_high", lambda state, config: state.get("score", 0) >= 60)
    graph = build(
        ["a", "high", "low"],
        [("a", "high", "is_high"), ("a", "low", None)],
    )

    result = Engine(graph, nodes, routers).run()

    assert result.state["grade"] == "A"
    assert result.path == ("a", "high")


def test_router_receives_config_and_state_separately() -> None:
    """路由签名固定为 (state, config)——config 来自节点声明，不来自运行数据。"""
    seen: dict[str, object] = {}

    def router(state, config):
        seen["state"] = dict(state)
        seen["config"] = dict(config)
        return True

    nodes = NodeRegistry()
    nodes.register(NodeDecl(type="a", versions=(1,)), lambda cfg, st: {"x": 1})
    nodes.register(NodeDecl(type="b", versions=(1,)), lambda cfg, st: {})
    routers = RouterRegistry()
    routers.register("r", router)

    graph = GraphSpec(
        id="g",
        nodes=(
            NodeSpec(id="a", type="a", config={"limit": 5}),
            NodeSpec(id="b", type="b"),
        ),
        edges=(EdgeSpec(source="a", target="b", router="r"),),
        entry="a",
    )
    Engine(graph, nodes, routers).run()

    assert seen["config"] == {"limit": 5}
    assert seen["state"] == {"x": 1}


def test_command_jumps_over_edges() -> None:
    nodes, routers = registries(
        a=lambda cfg, st: Command(goto="c", update={"skipped": "b"}),
        b=lambda cfg, st: {"ran_b": True},
        c=lambda cfg, st: {"ran_c": True},
    )
    graph = build(["a", "b", "c"], [("a", "b", None), ("b", "c", None)])

    result = Engine(graph, nodes, routers).run()

    assert result.path == ("a", "c")
    assert "ran_b" not in result.state
    assert result.state["skipped"] == "b"


# ---------------------------------------------------------------- 中断与恢复
def test_interrupt_resumes_after_json_roundtrip() -> None:
    def b(cfg, st):
        if not st.get("approved"):
            raise NodeInterrupt("需要审批", {"amount": st["amount"]})
        return {"settled": True}

    nodes, routers = registries(
        a=lambda cfg, st: {"amount": 100},
        b=b,
        c=lambda cfg, st: {"done": True},
    )
    graph = build(["a", "b", "c"], [("a", "b", None), ("b", "c", None)])

    first = Engine(graph, nodes, routers).run()
    assert first.status == "interrupted"
    assert first.interrupt is not None
    assert first.interrupt.node_id == "b"
    assert first.interrupt.payload == {"amount": 100}

    checkpoint = json.loads(json.dumps(first.checkpoint()))
    checkpoint["state"]["approved"] = True
    resumed = Engine(graph, nodes, routers).run(resume=checkpoint)

    assert resumed.status == "done"
    assert resumed.state == {"amount": 100, "approved": True, "settled": True, "done": True}


def test_nested_interrupt_does_not_rerun_parent_or_subgraph_head() -> None:
    """父图与子图已完成的节点都不能重跑——这是「嵌套恢复」的真正含义。"""
    calls = {"a": 0, "s1": 0, "s2": 0}

    def s2(cfg, st):
        calls["s2"] += 1
        if not st.get("ok"):
            raise NodeInterrupt("子图内审批")
        return {"s2": 1}

    main = GraphSpec(
        id="main",
        nodes=(
            NodeSpec(id="a", type="a"),
            NodeSpec(id="sub", type="SUB"),
            NodeSpec(id="c", type="c"),
        ),
        edges=(EdgeSpec(source="a", target="sub"), EdgeSpec(source="sub", target="c")),
        entry="a",
    )
    sub = GraphSpec(
        id="sub",
        nodes=(
            NodeSpec(id="s1", type="s1"),
            NodeSpec(id="s2", type="s2"),
        ),
        edges=(EdgeSpec(source="s1", target="s2"),),
        entry="s1",
    )

    nodes, routers = registries(
        a=lambda cfg, st: (calls.__setitem__("a", calls["a"] + 1), {"a": 1})[1],
        s1=lambda cfg, st: (calls.__setitem__("s1", calls["s1"] + 1), {"s1": 1})[1],
        s2=s2,
        c=lambda cfg, st: {"c": 1},
    )
    engine = Engine(main, nodes, routers, subgraphs={"SUB": sub})

    first = engine.run()
    assert first.status == "interrupted"
    assert first.stack_depth == 2
    assert first.interrupt.node_id == "s2"

    checkpoint = json.loads(json.dumps(first.checkpoint()))
    checkpoint["state"]["ok"] = True
    resumed = Engine(main, nodes, routers, subgraphs={"SUB": sub}).run(resume=checkpoint)

    assert resumed.status == "done"
    assert resumed.state == {"a": 1, "s1": 1, "ok": True, "s2": 1, "c": 1}
    assert calls == {"a": 1, "s1": 1, "s2": 2}


# ---------------------------------------------------------------- 并行
def test_fanout_merges_with_reducers() -> None:
    nodes, routers = registries(
        a=lambda cfg, st: FanOut(("x", "y")),
        x=lambda cfg, st: {"items": ["x"]},
        y=lambda cfg, st: {"items": ["y"]},
        done=lambda cfg, st: {},
    )
    graph = build(
        ["a", "x", "y", "done"],
        [
            ("a", "x", None),
            ("a", "y", None),
            ("x", "done", None),
            ("y", "done", None),
            ("a", "done", None),
        ],
    )
    engine = Engine(graph, nodes, routers, reducers={"items": operator.add})

    result = engine.run({"items": ["seed"]})

    assert result.state["items"] == ["seed", "x", "y"]


def test_send_batch_count_decided_at_runtime() -> None:
    def a(cfg, st):
        return SendBatch(tuple(Send("w", {"n": i}) for i in range(4)))

    nodes, routers = registries(
        a=a,
        w=lambda cfg, st: {"doubled": [st["n"] * 2]},
        done=lambda cfg, st: {},
    )
    graph = build(["a", "w", "done"], [("a", "w", None), ("a", "done", None), ("w", "done", None)])
    engine = Engine(graph, nodes, routers, reducers={"doubled": operator.add})

    result = engine.run()

    assert result.state["doubled"] == [0, 2, 4, 6]
    assert result.path == ("a", "done")


# ---------------------------------------------------------------- 失败策略
def test_fail_fast_is_default_and_wraps_branch_error() -> None:
    def boom(cfg, st):
        raise ValueError("分支炸了")

    nodes, routers = registries(
        a=lambda cfg, st: FanOut(("x", "y")),
        x=boom,
        y=lambda cfg, st: {"y": 1},
        done=lambda cfg, st: {},
    )
    graph = build(
        ["a", "x", "y", "done"],
        [
            ("a", "x", None),
            ("a", "y", None),
            ("x", "done", None),
            ("y", "done", None),
            ("a", "done", None),
        ],
    )

    with pytest.raises(NodeExecutionError) as info:
        Engine(graph, nodes, routers).run()

    # 并行分支的错误必须能定位到具体分支
    assert info.value.branch == "x"
    assert info.value.node_id == "x"
    assert "分支炸了" in str(info.value)


def test_collect_reports_every_failure() -> None:
    """``collect``：等全部分支跑完，一次报出所有失败（不是只报第一个）。"""

    def fail(cfg, st):
        raise ValueError(f"{st['n']} 失败")

    nodes = NodeRegistry(app_id="test.module")
    nodes.register(
        NodeDecl("a", (1,)),
        lambda cfg, st: SendBatch(
            tuple(Send("w", {"n": i}) for i in range(3)), on_branch_error="collect"
        ),
    )
    nodes.register(NodeDecl("w", (1,)), fail)
    nodes.register(NodeDecl("done", (1,)), lambda cfg, st: {})
    graph = build(
        ["a", "w", "done"],
        [("a", "w", None), ("a", "done", None), ("w", "done", None)],
    )

    with pytest.raises(EngineError) as info:
        Engine(graph, nodes, RouterRegistry()).run()

    message = str(info.value)
    assert "共 3 个" in message
    assert "0 失败" in message and "2 失败" in message


def test_best_effort_keeps_partial_results_and_marks_status() -> None:
    def w(cfg, st):
        if st["n"] == 1:
            raise ValueError("这条失败")
        return {"ok": [st["n"]]}

    nodes = NodeRegistry(app_id="test.module")
    nodes.register(
        NodeDecl("a", (1,)),
        lambda cfg, st: SendBatch(
            tuple(Send("w", {"n": i}) for i in range(3)), on_branch_error="best_effort"
        ),
    )
    nodes.register(NodeDecl("w", (1,)), w)
    nodes.register(NodeDecl("done", (1,)), lambda cfg, st: {})
    graph = build(["a", "w", "done"], [("a", "w", None), ("a", "done", None), ("w", "done", None)])

    result = Engine(graph, nodes, RouterRegistry(), reducers={"ok": operator.add}).run()

    assert result.status == "done_with_errors"
    assert sorted(result.state["ok"]) == [0, 2]
    assert len(result.errors) == 1
    assert result.errors[0].branch == "w"
    assert "这条失败" in str(result.errors[0].error)


# ---------------------------------------------------------------- 装配期校验
def test_unknown_node_type_fails_at_assembly() -> None:
    nodes, routers = registries(a=lambda cfg, st: {})
    graph = build(["a", "b"], [("a", "b", None)])

    with pytest.raises(UnknownNodeTypeError, match="没有注册实现"):
        Engine(graph, nodes, routers)


def test_node_version_must_be_declared() -> None:
    nodes = NodeRegistry(app_id="test.module")
    nodes.register(NodeDecl(type="a", versions=(1,)), lambda cfg, st: {})
    graph = GraphSpec(
        id="g",
        nodes=(
            NodeSpec(id="a", type="a", version=2),
            NodeSpec(id="b", type="b"),
        ),
        edges=(EdgeSpec(source="a", target="b"),),
        entry="a",
    )
    nodes.register(NodeDecl(type="b", versions=(1,)), lambda cfg, st: {})

    with pytest.raises(NodeVersionError) as info:
        Engine(graph, nodes, RouterRegistry())

    assert info.value.wanted == 2
    assert info.value.supported == (1,)


def test_unregistered_router_fails_at_assembly() -> None:
    nodes, routers = registries(
        a=lambda cfg, st: {},
        b=lambda cfg, st: {},
    )
    graph = build(["a", "b"], [("a", "b", "missing_router")])

    with pytest.raises(UnknownRouterError, match="没有注册"):
        Engine(graph, nodes, routers)


def _lookup(cfg: LookupConfig, st) -> dict:
    return {}


def test_config_is_validated_against_generated_schema() -> None:
    """config 的 schema 由实现的第一个参数注解生成（裁决 Q-09 §3）。"""
    nodes = NodeRegistry(app_id="test.module")
    nodes.register(NodeDecl("a", (1,)), _lookup)
    nodes.register(NodeDecl("b", (1,)), lambda cfg, st: {})

    # schema 确实从 dataclass 生成了
    assert nodes.schema("a")["properties"]["limit"]["type"] == "integer"
    assert nodes.schema("a")["required"] == ["order_id"]

    graph = GraphSpec(
        id="g",
        nodes=(
            NodeSpec(id="a", type="a", config={"order_id": "x", "limit": "不是数字"}),
            NodeSpec(id="b", type="b"),
        ),
        edges=(EdgeSpec(source="a", target="b"),),
        entry="a",
    )

    with pytest.raises(UnsupportedConfigError) as info:
        Engine(graph, nodes, RouterRegistry())

    assert "config.limit" in str(info.value)


def test_missing_required_config_field_is_rejected() -> None:
    nodes = NodeRegistry(app_id="test.module")
    nodes.register(NodeDecl("a", (1,)), _lookup)
    nodes.register(NodeDecl("b", (1,)), lambda cfg, st: {})
    graph = GraphSpec(
        id="g",
        nodes=(NodeSpec(id="a", type="a"), NodeSpec(id="b", type="b")),
        edges=(EdgeSpec(source="a", target="b"),),
        entry="a",
    )

    with pytest.raises(UnsupportedConfigError, match="order_id 是必填字段"):
        Engine(graph, nodes, RouterRegistry())


# ---------------------------------------------------------------- 环与路由失败
def test_loop_without_progress_is_detected() -> None:
    nodes, routers = registries(
        a=lambda cfg, st: {},
        b=lambda cfg, st: {},
    )
    graph = build(["a", "b"], [("a", "b", None), ("b", "a", None)])

    with pytest.raises(LoopDetectedError):
        Engine(graph, nodes, routers).run()


def test_no_route_is_a_clear_error() -> None:
    nodes = NodeRegistry()
    nodes.register(NodeDecl("a", (1,)), lambda cfg, st: {"x": 0})
    nodes.register(NodeDecl("b", (1,)), lambda cfg, st: {})
    routers = RouterRegistry()
    routers.register("never", lambda state, config: False)
    graph = build(["a", "b"], [("a", "b", "never")])

    with pytest.raises(NoRouteError, match="没有可走的出边"):
        Engine(graph, nodes, routers).run()
