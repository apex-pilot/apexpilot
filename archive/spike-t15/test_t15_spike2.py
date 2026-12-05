"""spike-2 验证用例：三项高风险语义。

1. 嵌套 ``interrupt``：子图内中断、父图恢复
2. ``Send`` 动态扇出：分支数量运行时决定
3. 状态 reducer：多分支写同一 key 的合并策略
"""

from __future__ import annotations

import json
import operator
import time

from mini_engine import MiniEngine, NodeInterrupt, Send, SendBatch

from apexpilot.kernel.graph import EdgeSpec, GraphSpec, NodeSpec


def graph(graph_id: str, nodes: list[str], edges: list[tuple[str, str]], entry: str = "A"):
    return GraphSpec(
        id=graph_id,
        nodes=tuple(NodeSpec(id=n, type=n) for n in nodes),
        edges=tuple(EdgeSpec(source=s, target=t) for s, t in edges),
        entry=entry,
    )


# ============================================================ 1 嵌套 interrupt
def build_nested():
    """MAIN: A → sub(子图) → C     SUB: S1 → S2(中断) → S3"""
    main = GraphSpec(
        id="main",
        nodes=(
            NodeSpec(id="A", type="A"),
            NodeSpec(id="sub", type="SUB"),
            NodeSpec(id="C", type="C"),
        ),
        edges=(EdgeSpec(source="A", target="sub"), EdgeSpec(source="sub", target="C")),
        entry="A",
    )
    sub = GraphSpec(
        id="sub",
        nodes=(
            NodeSpec(id="S1", type="S1"),
            NodeSpec(id="S2", type="S2"),
            NodeSpec(id="S3", type="S3"),
        ),
        edges=(EdgeSpec(source="S1", target="S2"), EdgeSpec(source="S2", target="S3")),
        entry="S1",
    )
    return main, sub


def test_nested_interrupt_resumes_inside_subgraph():
    """子图里的中断，恢复后从子图中断点继续，父图不重跑。"""
    calls = {"A": 0, "S1": 0, "S2": 0, "S3": 0, "C": 0}

    def a(state):
        calls["A"] += 1
        return {"a": 1}

    def s1(state):
        calls["S1"] += 1
        return {"s1": 1}

    def s2(state):
        calls["S2"] += 1
        if not state.get("approved"):
            raise NodeInterrupt("子图内需要审批", {"step": "s2"})
        return {"s2": 1}

    def s3(state):
        calls["S3"] += 1
        return {"s3": 1}

    def c(state):
        calls["C"] += 1
        return {"c": 1}

    impls = {"A": a, "S1": s1, "S2": s2, "S3": s3, "C": c}
    main, sub = build_nested()

    first = MiniEngine(main, impls, subgraphs={"SUB": sub}).run()

    assert first.status == "interrupted"
    assert first.stack_depth == 2, "中断发生在子图里，栈应该是两层"
    assert first.interrupt is not None
    assert first.interrupt.node_id == "S2"
    assert first.interrupt.stack_depth == 2
    assert first.state == {"a": 1, "s1": 1}

    # 跨进程：JSON 往返 + 外部把审批结果回填
    checkpoint = json.loads(json.dumps(first.checkpoint(), ensure_ascii=False))
    assert len(checkpoint["stack"]) == 2
    assert [f["graph_id"] for f in checkpoint["stack"]] == ["main", "sub"]
    checkpoint["state"]["approved"] = True

    resumed = MiniEngine(main, impls, subgraphs={"SUB": sub}).run(resume=checkpoint)

    assert resumed.status == "done"
    assert resumed.state == {
        "a": 1,
        "s1": 1,
        "approved": True,
        "s2": 1,
        "s3": 1,
        "c": 1,
    }
    # 关键：父图的 A 与子图的 S1 都不能重跑，只有被打断的 S2 重跑一次
    assert calls == {"A": 1, "S1": 1, "S2": 2, "S3": 1, "C": 1}


def test_three_level_nesting_keeps_full_stack():
    """三层嵌套：栈深度与恢复都要正确，证明不是「两层特例」。"""
    outer = GraphSpec(
        id="outer",
        nodes=(NodeSpec(id="O1", type="O1"), NodeSpec(id="mid", type="MID")),
        edges=(EdgeSpec(source="O1", target="mid"),),
        entry="O1",
    )
    middle = GraphSpec(
        id="middle",
        nodes=(NodeSpec(id="M1", type="M1"), NodeSpec(id="inner", type="INNER")),
        edges=(EdgeSpec(source="M1", target="inner"),),
        entry="M1",
    )
    inner = GraphSpec(
        id="inner",
        nodes=(NodeSpec(id="I1", type="I1"), NodeSpec(id="I2", type="I2")),
        edges=(EdgeSpec(source="I1", target="I2"),),
        entry="I1",
    )

    def i2(state):
        if not state.get("ok"):
            raise NodeInterrupt("最内层审批")
        return {"done": True}

    impls = {
        "O1": lambda s: {"o1": 1},
        "M1": lambda s: {"m1": 1},
        "I1": lambda s: {"i1": 1},
        "I2": i2,
    }
    engine = MiniEngine(outer, impls, subgraphs={"MID": middle, "INNER": inner})

    first = engine.run()
    assert first.stack_depth == 3
    assert first.interrupt.node_id == "I2"

    checkpoint = json.loads(json.dumps(first.checkpoint()))
    checkpoint["state"]["ok"] = True
    resumed = MiniEngine(outer, impls, subgraphs={"MID": middle, "INNER": inner}).run(
        resume=checkpoint
    )

    assert resumed.status == "done"
    assert resumed.state == {"o1": 1, "m1": 1, "i1": 1, "ok": True, "done": True}


# ============================================================ 2 Send 动态扇出
def test_send_batch_fanout_count_decided_at_runtime():
    """分支数量由运行时数据决定（这里 5 个），不是图里写死的。"""
    spec = graph("send", ["A", "W", "MERGE"], [("A", "W"), ("A", "MERGE"), ("W", "MERGE")])

    def a(state):
        return SendBatch(tuple(Send("W", {"item": i}) for i in range(5)))

    def worker(state):
        return {"doubled": [state["item"] * 2]}

    engine = MiniEngine(
        spec, {"A": a, "W": worker, "MERGE": lambda s: {}}, reducers={"doubled": operator.add}
    )
    result = engine.run()

    assert result.status == "done"
    assert result.state["doubled"] == [0, 2, 4, 6, 8]
    assert list(result.path) == ["A", "MERGE"]


def test_send_branches_run_in_parallel():
    spec = graph("sendp", ["A", "W", "MERGE"], [("A", "W"), ("A", "MERGE"), ("W", "MERGE")])
    delay = 0.12

    def a(state):
        return SendBatch(tuple(Send("W", {"item": i}) for i in range(4)))

    def worker(state):
        time.sleep(delay)
        return {"hits": [1]}

    engine = MiniEngine(
        spec, {"A": a, "W": worker, "MERGE": lambda s: {}}, reducers={"hits": operator.add}
    )
    result = engine.run()

    assert result.state["hits"] == [1, 1, 1, 1]
    assert result.elapsed < delay * 2.5, f"耗时 {result.elapsed:.2f}s 看起来是串行的"


# ============================================================ 3 状态 reducer
def test_reducer_appends_to_existing_list():
    """分支返回增量，reducer 负责与已有旧值合并（list 追加）。"""
    spec = graph(
        "red", ["A", "B1", "B2", "C"], [("A", "B1"), ("A", "B2"), ("B1", "C"), ("B2", "C")]
    )

    def a(state):
        from mini_engine import FanOut

        return FanOut(("B1", "B2"))

    engine = MiniEngine(
        spec,
        {
            "A": a,
            "B1": lambda s: {"messages": ["b1"]},
            "B2": lambda s: {"messages": ["b2"]},
            "C": lambda s: {},
        },
        reducers={"messages": operator.add},
    )
    result = engine.run({"messages": ["start"]})

    assert result.state["messages"] == ["start", "b1", "b2"]


def test_reducer_sum_numbers():
    spec = graph(
        "sum", ["A", "B1", "B2", "C"], [("A", "B1"), ("A", "B2"), ("B1", "C"), ("B2", "C")]
    )

    def a(state):
        from mini_engine import FanOut

        return FanOut(("B1", "B2"))

    engine = MiniEngine(
        spec,
        {
            "A": a,
            "B1": lambda s: {"total": 3},
            "B2": lambda s: {"total": 4},
            "C": lambda s: {},
        },
        reducers={"total": operator.add},
    )
    result = engine.run({"total": 10})

    assert result.state["total"] == 17  # 10 + 3 + 4


def test_without_reducer_later_branch_overwrites():
    """没有声明 reducer 的 key，按声明顺序后者覆盖——这是明确的约定，不是意外。"""
    spec = graph(
        "ovr", ["A", "B1", "B2", "C"], [("A", "B1"), ("A", "B2"), ("B1", "C"), ("B2", "C")]
    )

    def a(state):
        from mini_engine import FanOut

        return FanOut(("B1", "B2"))

    engine = MiniEngine(
        spec,
        {
            "A": a,
            "B1": lambda s: {"winner": "b1"},
            "B2": lambda s: {"winner": "b2"},
            "C": lambda s: {},
        },
    )
    result = engine.run()

    assert result.state["winner"] == "b2"
