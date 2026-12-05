"""T15 spike 验证用例：九项判据，每项对应一个「自研能不能扛住」的问题。

跑法：
    cd sdk/apexpilot-framework
    .venv/bin/python -m pytest spike/t15 -q -p no:cacheprovider
"""

from __future__ import annotations

import json
import time

import pytest
from mini_engine import (
    Command,
    FanOut,
    GraphRunError,
    LoopDetectedError,
    MiniEngine,
    NodeExecutionError,
    NodeInterrupt,
    NoRouteError,
)

from apexpilot.kernel.graph import EdgeSpec, GraphSpec, NodeSpec


def make_graph(nodes: list[str], edges: list[tuple[str, str, str | None]], entry: str = "A"):
    # 每个节点自己是自己的 type：实现按 type 注册（Q-09 裁决），id 只是图内实例名
    return GraphSpec(
        id="spike",
        nodes=tuple(NodeSpec(id=n, type=n) for n in nodes),
        edges=tuple(EdgeSpec(source=s, target=t, router=c) for s, t, c in edges),
        entry=entry,
    )


# ---------------------------------------------------------------- 1 线性
def test_linear_graph_runs_in_order():
    spec = make_graph(["A", "B", "C"], [("A", "B", None), ("B", "C", None)])
    order: list[str] = []

    def make(name: str, key: str):
        def fn(state):
            order.append(name)
            return {key: 1}

        return fn

    engine = MiniEngine(spec, {"A": make("A", "a"), "B": make("B", "b"), "C": make("C", "c")})
    result = engine.run()

    assert result.status == "done"
    assert order == ["A", "B", "C"]
    assert result.state == {"a": 1, "b": 1, "c": 1}
    assert result.steps == 3


# ---------------------------------------------------------------- 2 条件分支
@pytest.mark.parametrize(
    ("value", "expected"),
    [(10, ["A", "B", "D"]), (-5, ["A", "C", "D"])],
)
def test_conditional_branch_routes_by_state(value: int, expected: list[str]):
    spec = make_graph(
        ["A", "B", "C", "D"],
        [
            ("A", "B", "x > 0"),
            ("A", "C", "x <= 0"),
            ("B", "D", None),
            ("C", "D", None),
        ],
    )

    def a(state):
        return {"x": value}

    engine = MiniEngine(
        spec,
        {"A": a, "B": lambda s: {"via": "B"}, "C": lambda s: {"via": "C"}, "D": lambda s: {}},
    )
    result = engine.run()

    assert list(result.path) == expected
    assert result.state["via"] == expected[1]


# ---------------------------------------------------------------- 3 interrupt 恢复
def test_interrupt_survives_json_roundtrip_and_resumes_identically():
    spec = make_graph(["A", "B", "C"], [("A", "B", None), ("B", "C", None)])

    def a(state):
        return {"amount": 100, "currency": "CNY"}

    def b(state):
        if not state.get("approved"):
            # 打断点：这里之后的部分恢复时会重跑，所以必须可重放
            raise NodeInterrupt("需要审批", {"amount": state["amount"]})
        return {"approved_amount": state["amount"], "approved": True}

    def c(state):
        return {"settled": True}

    engine = MiniEngine(spec, {"A": a, "B": b, "C": c})
    first = engine.run()

    assert first.status == "interrupted"
    assert first.interrupt is not None
    assert first.interrupt.node_id == "B"
    assert first.interrupt.payload == {"amount": 100}
    assert first.state == {"amount": 100, "currency": "CNY"}

    # 模拟「存库 → 新进程」：JSON 往返，且外部把审批结果回填进 state
    checkpoint = json.loads(json.dumps(first.checkpoint(), ensure_ascii=False))
    checkpoint["state"]["approved"] = True

    resumed = MiniEngine(spec, {"A": a, "B": b, "C": c}).run(resume=checkpoint)

    assert resumed.status == "done"
    assert resumed.state == {
        "amount": 100,
        "currency": "CNY",
        "approved": True,
        "approved_amount": 100,
        "settled": True,
    }
    # 被打断的 B 重跑一次，A 不重跑
    assert list(resumed.path) == ["A", "B", "C"]
    assert first.steps == 2  # A 执行 + B 抛中断
    assert resumed.steps == 2  # B 重跑 + C


# ---------------------------------------------------------------- 4 并发分支
def test_fanout_runs_in_parallel_and_merges_deterministically():
    spec = make_graph(
        ["A", "B1", "B2", "B3", "C"],
        [
            ("A", "B1", None),
            ("A", "B2", None),
            ("A", "B3", None),
            ("B1", "C", None),
            ("B2", "C", None),
            ("B3", "C", None),
            ("A", "C", None),
        ],
    )
    delay = 0.12

    def branch(name: str):
        def fn(state):
            time.sleep(delay)
            return {f"out_{name}": name}

        return fn

    def a(state):
        return FanOut(("B1", "B2", "B3"))

    engine = MiniEngine(
        spec,
        {"A": a, "B1": branch("b1"), "B2": branch("b2"), "B3": branch("b3"), "C": lambda s: {}},
    )
    result = engine.run()

    assert result.status == "done"
    # 真并行：三个分支串行需 3*delay，并行应接近 1*delay
    assert result.elapsed < delay * 2.5, f"耗时 {result.elapsed:.2f}s 看起来是串行的"
    assert result.state == {"out_b1": "b1", "out_b2": "b2", "out_b3": "b3"}
    assert list(result.path) == ["A", "C"]


def test_fanout_merge_order_is_declaration_order_not_schedule_order():
    """两个分支写同一个 key 时，结果必须由声明顺序决定，与线程调度无关。"""
    spec = make_graph(
        ["A", "B1", "B2", "C"],
        [
            ("A", "B1", None),
            ("A", "B2", None),
            ("B1", "C", None),
            ("B2", "C", None),
            ("A", "C", None),
        ],
    )

    def slow_first(state):
        time.sleep(0.1)
        return {"winner": "b1"}

    engine = MiniEngine(
        spec,
        {
            "A": lambda s: FanOut(("B1", "B2")),
            "B1": slow_first,
            "B2": lambda s: {"winner": "b2"},  # 更快，但声明在后 → 应被它覆盖
            "C": lambda s: {},
        },
    )
    for _ in range(5):  # 多跑几次，避免偶然
        assert engine.run().state["winner"] == "b2"


# ---------------------------------------------------------------- 5 Command 跳转
def test_command_jumps_over_edges():
    spec = make_graph(["A", "B", "C"], [("A", "B", None), ("B", "C", None)])
    visited: list[str] = []

    def a(state):
        visited.append("A")
        return Command(goto="C", update={"skipped": "B"})

    def b(state):
        visited.append("B")
        return {}

    def c(state):
        visited.append("C")
        return {}

    result = MiniEngine(spec, {"A": a, "B": b, "C": c}).run()

    assert visited == ["A", "C"]
    assert list(result.path) == ["A", "C"]
    assert result.state["skipped"] == "B"


# ---------------------------------------------------------------- 6 环检出
def test_infinite_loop_without_state_progress_is_detected():
    spec = make_graph(["A", "B"], [("A", "B", None), ("B", "A", None)])
    engine = MiniEngine(spec, {"A": lambda s: {}, "B": lambda s: {}})

    with pytest.raises(LoopDetectedError) as info:
        engine.run()

    assert "状态指纹" in str(info.value)


def test_loop_that_does_progress_is_allowed_up_to_budget():
    """状态在推进的循环是合法的（如重试），由步数预算兜底而非环检测误杀。

    注意：所有条件边都为假且没有无条件兜底边时，引擎报 ``NoRouteError`` 而不是
    静默结束——配置写漏了兜底边应当立刻暴露。
    """
    spec = GraphSpec(
        id="retry",
        nodes=tuple(NodeSpec(id=n, type=n) for n in ("A", "B", "DONE")),
        edges=(
            EdgeSpec(source="A", target="B"),
            EdgeSpec(source="B", target="A", router="count < 3"),
            EdgeSpec(source="B", target="DONE", router="count >= 3"),
        ),
        entry="A",
    )

    def a(state):
        return {"count": state.get("count", 0) + 1}

    engine = MiniEngine(spec, {"A": a, "B": lambda s: {}, "DONE": lambda s: {"finished": True}})
    result = engine.run()

    # A 跑 3 次（count 1→2→3），B 在第 3 次判定时走终止边
    assert result.state == {"count": 3, "finished": True}
    assert list(result.path) == ["A", "B", "A", "B", "A", "B", "DONE"]
    assert result.steps == 7


# ---------------------------------------------------------------- 7 错误传播
def test_node_error_carries_node_and_path():
    spec = make_graph(["A", "B"], [("A", "B", None)])

    def boom(state):
        raise ValueError("数据库超时")

    engine = MiniEngine(spec, {"A": lambda s: {"a": 1}, "B": boom})

    with pytest.raises(NodeExecutionError) as info:
        engine.run()

    assert info.value.node_id == "B"
    assert info.value.path == ("A", "B")
    assert "数据库超时" in str(info.value)
    assert isinstance(info.value.cause, ValueError)


# ---------------------------------------------------------------- 8 无路由
def test_no_route_is_a_clear_error():
    spec = make_graph(["A", "B"], [("A", "B", "x > 0")])
    engine = MiniEngine(spec, {"A": lambda s: {"x": 0}, "B": lambda s: {}})

    with pytest.raises(NoRouteError) as info:
        engine.run()

    assert "没有可走的出边" in str(info.value)


# ---------------------------------------------------------------- 9 条件表达式写错
def test_broken_condition_expression_is_reported():
    spec = make_graph(["A", "B"], [("A", "B", "x == ")])  # 语法错误
    engine = MiniEngine(spec, {"A": lambda s: {"x": 1}, "B": lambda s: {}})

    with pytest.raises(GraphRunError) as info:
        engine.run()

    assert "求值失败" in str(info.value)
