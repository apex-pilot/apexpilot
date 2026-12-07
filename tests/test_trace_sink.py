"""事件 → span 自动配对（TracingSink）。

重点守卫四件事：

1. 一次 run 产出 **1 根 + N 子**的合法 span 树，父子关系正确；
2. 循环里同一节点跑多轮时，``node_end`` 不会关错 span（配对键必须含 step）；
3. 找不到配对的 end 只**计数**，不抛异常；
4. 观察者出问题**绝不能**影响业务——下游 sink 抛异常也要被吞掉。
"""

from __future__ import annotations

from typing import Any

from apexpilot.agentkit import TracingSink
from apexpilot.agentkit.engine.events import (
    FANOUT,
    NODE_END,
    NODE_ERROR,
    NODE_START,
    RUN_END,
    RUN_START,
)
from apexpilot.kernel.trace import Tracer


def _run_two_nodes(tracer: Tracer) -> TracingSink:
    sink = TracingSink(tracer)
    sink(RUN_START, {"run_id": "r1"})
    sink(NODE_START, {"node_id": "a", "step": 1})
    sink(NODE_END, {"node_id": "a", "step": 1})
    sink(NODE_START, {"node_id": "b", "step": 2})
    sink(NODE_END, {"node_id": "b", "step": 2})
    sink(RUN_END, {})
    return sink


# ------------------------------------------------------------------ 树结构


def test_creates_root_and_child_spans() -> None:
    tracer = Tracer(app_id="t")
    sink = _run_two_nodes(tracer)
    spans = tracer.spans()
    assert len(spans) == 3
    root = [s for s in spans if s.parent_span_id is None]
    children = [s for s in spans if s.parent_span_id is not None]
    assert len(root) == 1 and root[0].name == "run"
    assert len(children) == 2
    assert {c.name for c in children} == {"node:a", "node:b"}
    # 子 span 都挂在根下
    assert all(c.parent_span_id == root[0].span_id for c in children)
    assert sink.open_spans == 0
    assert sink.closed_spans == 3


def test_all_spans_closed_after_run_end() -> None:
    tracer = Tracer(app_id="t")
    _run_two_nodes(tracer)
    for span in tracer.spans():
        assert span.end is not None, f"{span.name} 没有结束时间"
        assert span.status == "ok"


def test_node_error_marks_span_error() -> None:
    tracer = Tracer(app_id="t")
    sink = TracingSink(tracer)
    sink(RUN_START, {})
    sink(NODE_START, {"node_id": "boom", "step": 1})
    sink(NODE_ERROR, {"node_id": "boom", "step": 1, "error": "炸了"})
    sink(RUN_END, {})
    node_span = next(s for s in tracer.spans() if s.name == "node:boom")
    assert node_span.status == "error"
    assert node_span.error == "炸了"


# ------------------------------------------------------------------ 配对正确性


def test_loop_same_node_pairs_by_step() -> None:
    """同一节点跑两轮：step 不同，必须配成两个独立 span，不能互相关掉。"""
    tracer = Tracer(app_id="t")
    sink = TracingSink(tracer)
    sink(RUN_START, {})
    sink(NODE_START, {"node_id": "loop", "step": 1})
    sink(NODE_START, {"node_id": "loop", "step": 2})
    # 先关第二轮，再关第一轮（乱序也不能串）
    sink(NODE_END, {"node_id": "loop", "step": 2})
    sink(NODE_END, {"node_id": "loop", "step": 1})
    sink(RUN_END, {})
    loop_spans = [s for s in tracer.spans() if s.name == "node:loop"]
    assert len(loop_spans) == 2
    assert all(s.end is not None for s in loop_spans)
    assert sink.orphan_ends == 0


def test_orphan_end_is_counted_not_raised() -> None:
    tracer = Tracer(app_id="t")
    sink = TracingSink(tracer)
    sink(RUN_START, {})
    sink(NODE_END, {"node_id": "never-started", "step": 1})  # 没有配对的 start
    sink(RUN_END, {})
    assert sink.orphan_ends == 1


def test_run_end_closes_leaked_node_spans() -> None:
    """节点没发 node_end 就结束 run：根 span 不能先结束，子 span 也不能挂起。"""
    tracer = Tracer(app_id="t")
    sink = TracingSink(tracer)
    sink(RUN_START, {})
    sink(NODE_START, {"node_id": "stuck", "step": 1})
    sink(RUN_END, {})
    assert sink.open_spans == 0
    stuck = next(s for s in tracer.spans() if s.name == "node:stuck")
    assert stuck.end is not None
    assert stuck.status == "error"


def test_unmapped_events_do_not_create_spans() -> None:
    tracer = Tracer(app_id="t")
    sink = TracingSink(tracer)
    sink(RUN_START, {})
    sink(FANOUT, {"node_id": "x", "step": 1})
    sink(RUN_END, {})
    assert len(tracer.spans()) == 1  # 只有 run 根


def test_previous_run_not_closed_is_cleaned_on_new_run() -> None:
    tracer = Tracer(app_id="t")
    sink = TracingSink(tracer)
    sink(RUN_START, {})
    sink(NODE_START, {"node_id": "a", "step": 1})
    # 上一轮异常退出，直接开始新一轮
    sink(RUN_START, {})
    sink(RUN_END, {})
    assert sink.open_spans == 0


# ------------------------------------------------------------------ 下游串联与容错


def test_forwards_to_downstream_and_returns_its_offset() -> None:
    seen: list[str] = []

    def downstream(event_type: str, payload: Any, checkpoint: Any) -> int:
        seen.append(event_type)
        return 42

    sink = TracingSink(Tracer(app_id="t"), downstream)
    assert sink(RUN_START, {}) == 42
    assert seen == [RUN_START]


def test_downstream_exception_is_swallowed() -> None:
    def downstream(event_type: str, payload: Any, checkpoint: Any) -> int:
        raise RuntimeError("下游炸了")

    tracer = Tracer(app_id="t")
    sink = TracingSink(tracer, downstream)
    # 不得上抛
    assert sink(RUN_START, {}) == -1
    # 且 span 仍然正常开出来
    assert sink.open_spans == 1


def test_malformed_payload_is_swallowed() -> None:
    """观察者遇到脏数据只能计数，不能把业务带崩。"""
    sink = TracingSink(Tracer(app_id="t"))
    sink(RUN_START, {})
    sink(NODE_START, {})  # 没有 node_id
    sink(NODE_START, {"node_id": None, "step": "not-int"})
    sink(RUN_END, {})
    assert sink.open_spans == 0


def test_repr_is_informative() -> None:
    sink = TracingSink(Tracer(app_id="t"))
    text = repr(sink)
    assert "open=" in text and "closed=" in text and "orphan=" in text
