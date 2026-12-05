"""G-SDK-5 门禁：复杂图端到端。

方案里对 G-SDK-5 的定义是「含 branch / interrupt 恢复 / 并发分支的复杂图端到端
跑通，**恢复后状态逐字段一致**」。这条门禁不是再测一遍单个能力，而是证明三者
**组合起来**仍然正确——单独能跑、组合起来出问题，是图执行器最典型的失败模式。

这条图同时具备：

- 条件路由（classify 之后按分数分流）
- 并发分支（FanOut 两个分支，带 reducer 归并）
- 子图（enrich 是一个独立子图）
- 中断与恢复（approve 节点等审批）
- 恢复后继续（settle → 结束）
"""

from __future__ import annotations

import json
import operator
from dataclasses import dataclass

from apexpilot.agentkit.engine import (
    Engine,
    FanOut,
    NodeInterrupt,
    NodeRegistry,
    RouterRegistry,
)
from apexpilot.kernel import EdgeSpec, GraphSpec, NodeDecl, NodeSpec


@dataclass(frozen=True)
class ClassifyConfig:
    threshold: int = 60


def _graph() -> GraphSpec:
    return GraphSpec(
        id="g-sdk-5.main",
        nodes=(
            NodeSpec(id="ingest", type="ingest"),
            NodeSpec(id="classify", type="classify", config={"threshold": 60}),
            NodeSpec(id="fan", type="fan"),
            NodeSpec(id="fast", type="fast"),
            NodeSpec(id="deep", type="deep"),
            NodeSpec(id="enrich", type="ENRICH"),
            NodeSpec(id="merge", type="merge"),
            NodeSpec(id="approve", type="approve"),
            NodeSpec(id="settle", type="settle"),
        ),
        edges=(
            EdgeSpec(source="ingest", target="classify"),
            EdgeSpec(source="classify", target="fan", router="is_high"),
            EdgeSpec(source="classify", target="fast", router="is_low"),
            EdgeSpec(source="fast", target="enrich"),
            # 这三条是分支的「声明用」边（满足可达性校验），FanOut 运行时不会走它们
            EdgeSpec(source="fan", target="deep"),
            EdgeSpec(source="fan", target="enrich"),
            EdgeSpec(source="deep", target="merge"),
            EdgeSpec(source="enrich", target="merge"),
            # 这条才是 FanOut 之后的实际路由目标（fan-in）
            EdgeSpec(source="fan", target="merge"),
            EdgeSpec(source="merge", target="approve"),
            EdgeSpec(source="approve", target="settle"),
        ),
        entry="ingest",
    )


def _subgraph() -> GraphSpec:
    return GraphSpec(
        id="g-sdk-5.enrich",
        nodes=(
            NodeSpec(id="dedupe", type="dedupe"),
            NodeSpec(id="tag", type="tag"),
        ),
        edges=(EdgeSpec(source="dedupe", target="tag"),),
        entry="dedupe",
    )


def _registries() -> tuple[NodeRegistry, RouterRegistry]:
    nodes = NodeRegistry(app_id="sdk.gate")
    nodes.register(NodeDecl("ingest", (1,)), lambda cfg, st: {"score": 88, "items": ["raw"]})
    nodes.register(NodeDecl("classify", (1,)), lambda cfg, st: {"threshold": cfg["threshold"]})
    nodes.register(NodeDecl("fan", (1,)), lambda cfg, st: FanOut(("deep", "enrich")))
    nodes.register(NodeDecl("fast", (1,)), lambda cfg, st: {"path": ["fast"]})
    nodes.register(NodeDecl("deep", (1,)), lambda cfg, st: {"path": ["deep"]})
    nodes.register(NodeDecl("dedupe", (1,)), lambda cfg, st: {"items": ["deduped"]})
    nodes.register(NodeDecl("tag", (1,)), lambda cfg, st: {"tagged": True})

    def approve(cfg, st):
        if not st.get("approved"):
            # 副作用必须放在这行之后——恢复时这个节点会从头重跑
            raise NodeInterrupt("需要审批", {"score": st["score"]})
        return {"approved_at": "now"}

    nodes.register(NodeDecl("approve", (1,)), approve)
    nodes.register(NodeDecl("merge", (1,)), lambda cfg, st: {})
    nodes.register(NodeDecl("settle", (1,)), lambda cfg, st: {"settled": True})

    routers = RouterRegistry()
    routers.register("is_high", lambda state, config: state["score"] >= config.get("threshold", 0))
    routers.register("is_low", lambda state, config: state["score"] < config.get("threshold", 0))
    return nodes, routers


def _engine() -> Engine:
    nodes, routers = _registries()
    return Engine(
        _graph(),
        nodes,
        routers,
        subgraphs={"ENRICH": _subgraph()},
        reducers={"path": operator.add, "items": operator.add},
    )


def test_complex_graph_interrupt_then_resume_keeps_state_identical() -> None:
    first = _engine().run()

    # 1. 中断发生在主图的 approve（enrich 子图已跑完并弹栈，所以栈深是 1）
    assert first.status == "interrupted"
    assert first.interrupt is not None
    assert first.interrupt.node_id == "approve"
    assert first.interrupt.stack_depth == 1
    assert first.interrupt.payload == {"score": 88}

    # 2. 中断前的成果必须完整保留：路由、并发分支、reducer 归并、子图结果
    before = dict(first.state)
    assert before["score"] == 88
    assert before["threshold"] == 60
    assert sorted(before["path"]) == ["deep"]
    assert before["items"] == ["deduped"]  # 子图内部是串行覆盖，不过外层 reducer
    assert before["tagged"] is True
    assert "approved" not in before

    # 3. 走一遍 JSON 往返，模拟「存库 → 新进程恢复」
    checkpoint = json.loads(json.dumps(first.checkpoint(), ensure_ascii=False))
    assert [frame["graph_id"] for frame in checkpoint["stack"]] == ["g-sdk-5.main"]
    checkpoint["state"]["approved"] = True

    resumed = _engine().run(resume=checkpoint)

    # 4. 恢复后跑完，且中断前的每一个字段都逐字未变
    assert resumed.status == "done"
    for key, value in before.items():
        assert resumed.state[key] == value, f"字段 {key} 在恢复后被改动了"

    assert resumed.state["approved"] is True
    assert resumed.state["approved_at"] == "now"
    assert resumed.state["settled"] is True


def test_resume_does_not_rerun_upstream_nodes() -> None:
    """恢复只能重跑被打断的那个节点，上游一律不重跑。"""
    calls: list[str] = []
    base, routers = _registries()

    nodes = NodeRegistry(app_id="sdk.gate")
    for node_type in base.types():
        impl = base.resolve(node_type)
        if node_type == "ingest":

            def counted(cfg, state, _impl=impl):
                calls.append("ingest")
                return _impl(cfg, state)

            nodes.register(NodeDecl(node_type, (1,)), counted)
        else:
            nodes.register(NodeDecl(node_type, (1,)), impl)

    def build_engine() -> Engine:
        return Engine(
            _graph(),
            nodes,
            routers,
            subgraphs={"ENRICH": _subgraph()},
            reducers={"path": operator.add, "items": operator.add},
        )

    first = build_engine().run()
    assert first.status == "interrupted"
    assert calls == ["ingest"], "第一次执行里 ingest 只该跑一次"

    checkpoint = json.loads(json.dumps(first.checkpoint()))
    checkpoint["state"]["approved"] = True
    resumed = build_engine().run(resume=checkpoint)

    assert resumed.status == "done"
    assert calls == ["ingest"], "恢复后 ingest 不能重跑"


def test_interrupt_inside_non_parallel_subgraph_has_stack_depth_two() -> None:
    """子图内中断：栈深 2，恢复从子图中断点继续。

    注意与上一条的区别：并行分支里的子图**不支持**中断（多分支各自的中断点
    无法收敛成一个恢复点），所以这条用例走的是串行路径。
    """
    calls = {"s1": 0, "s2": 0}

    def s2(cfg, st):
        calls["s2"] += 1
        if not st.get("ok"):
            raise NodeInterrupt("子图内等审批")
        return {"s2": 1}

    main = GraphSpec(
        id="gate2.main",
        nodes=(NodeSpec(id="a", type="a"), NodeSpec(id="sub", type="SUB2")),
        edges=(EdgeSpec(source="a", target="sub"),),
        entry="a",
    )
    sub = GraphSpec(
        id="gate2.sub",
        nodes=(NodeSpec(id="s1", type="s1"), NodeSpec(id="s2", type="s2")),
        edges=(EdgeSpec(source="s1", target="s2"),),
        entry="s1",
    )

    nodes = NodeRegistry(app_id="sdk.gate")
    nodes.register(NodeDecl("a", (1,)), lambda cfg, st: {"a": 1})

    def s1(cfg, st):
        calls["s1"] += 1
        return {"s1": 1}

    nodes.register(NodeDecl("s1", (1,)), s1)
    nodes.register(NodeDecl("s2", (1,)), s2)

    def build() -> Engine:
        return Engine(main, nodes, RouterRegistry(), subgraphs={"SUB2": sub})

    first = build().run()
    assert first.status == "interrupted"
    assert first.interrupt is not None
    assert first.interrupt.node_id == "s2"
    assert first.stack_depth == 2

    checkpoint = json.loads(json.dumps(first.checkpoint()))
    assert [f["graph_id"] for f in checkpoint["stack"]] == ["gate2.main", "gate2.sub"]
    checkpoint["state"]["ok"] = True

    resumed = build().run(resume=checkpoint)
    assert resumed.status == "done"
    assert resumed.state == {"a": 1, "s1": 1, "ok": True, "s2": 1}
    assert calls == {"s1": 1, "s2": 2}, "子图头部不能重跑，只有被打断的 s2 重跑"
