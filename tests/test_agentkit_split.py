"""agentkit 四个子包（state / graph / prompt / memory）的行为。

这四个包是从 ``agent`` 与 ``engine`` 里抽出来的，所以测试要回答的不是「它们能跑」，
而是「抽出来之后语义没变，且各自守住了原来散落在两处的约束」：

- ``state``：合并语义三条分支，少一条就会让并行分支结果依赖执行顺序；
- ``graph``：错误在**声明那一行**就报出来，而不是等结构校验器反查；
- ``prompt``：只替换声明过的变量（提示词里常有 JSON），漏传变量要一次报全；
- ``memory``：窗口首条不能是工具消息，否则模型 API 直接拒。
"""

from __future__ import annotations

import pytest

from apexpilot.agentkit import (
    FewShot,
    Graph,
    GraphError,
    HistoryWindow,
    PromptError,
    PromptTemplate,
    State,
    apply_reducers,
    chain,
    fingerprint,
    merge_value,
    trim_history,
)
from apexpilot.agentkit.message import Message, Role
from apexpilot.kernel.errors import GraphValidationError


# ---------------------------------------------------------------- state
def test_merge_value_appends_with_reducer_on_parallel_branches() -> None:
    merged: State = {}
    base: State = {"items": ["base"]}
    merge_value(merged, "items", ["a"], base, lambda left, right: [*left, *right])
    merge_value(merged, "items", ["b"], base, lambda left, right: [*left, *right])
    # 第二次合并要叠在第一次的结果上，而不是覆盖
    assert merged["items"] == ["base", "a", "b"]


def test_merge_value_without_reducer_overwrites() -> None:
    merged: State = {"x": 1}
    merge_value(merged, "x", 2, {})
    assert merged["x"] == 2


def test_merge_value_uses_base_when_key_not_yet_merged() -> None:
    """少了这条分支：先写分支与后写分支会得到不同结果，串行时还看不出来。"""
    merged: State = {}
    merge_value(merged, "n", 5, {"n": 10}, lambda left, right: left + right)
    assert merged["n"] == 15


def test_apply_reducers_does_not_mutate_inputs() -> None:
    base: State = {"items": [1]}
    patch = {"items": [2]}
    result = apply_reducers(base, patch, {"items": lambda left, right: [*left, *right]})
    assert result == {"items": [1, 2]}
    assert base == {"items": [1]}
    assert patch == {"items": [2]}


def test_fingerprint_is_stable_and_order_independent() -> None:
    assert fingerprint({"a": 1, "b": 2}) == fingerprint({"b": 2, "a": 1})
    assert fingerprint({"a": 1}) != fingerprint({"a": 2})


def test_fingerprint_survives_unserializable_values() -> None:
    """指纹在检查点比对路径上，不能因为一个日志字段不可序列化就中断运行。"""

    class Weird:
        def __repr__(self) -> str:
            return "<weird>"

    assert isinstance(fingerprint({"x": Weird()}), str)


# ---------------------------------------------------------------- graph
def test_chain_builds_valid_spec_with_first_node_as_entry() -> None:
    spec = chain("plan", "act", "report").build()
    assert spec.entry == "plan"
    assert [node.id for node in spec.nodes] == ["plan", "act", "report"]
    assert [(edge.source, edge.target) for edge in spec.edges] == [
        ("plan", "act"),
        ("act", "report"),
    ]


def test_edge_to_unknown_node_fails_at_declaration() -> None:
    """报错要指向写错的那一行，而不是等结构校验器只给出一个 id。"""
    graph = Graph("g").node("a", entry=True)
    with pytest.raises(GraphError, match="未声明的节点"):
        graph.edge("a", "b")


def test_duplicate_node_and_duplicate_entry_are_rejected() -> None:
    graph = Graph("g").node("a", entry=True)
    with pytest.raises(GraphError, match="重复声明"):
        graph.node("a")
    with pytest.raises(GraphError, match="已经有入口"):
        graph.node("b", entry=True)


def test_structure_validation_is_reused_from_kernel() -> None:
    """自环/不可达交给 kernel 的校验器：两份校验迟早给出两种结论。"""
    graph = Graph("g").node("a", entry=True).node("b").node("isolated").edge("a", "b")
    with pytest.raises(GraphValidationError):
        graph.build()


def test_to_dict_is_serializable_and_complete() -> None:
    payload = Graph("g").node("a", entry=True, config={"k": 1}).node("b").chain("a", "b").to_dict()
    assert payload["id"] == "g"
    assert payload["entry"] == "a"
    assert payload["nodes"][0]["config"] == {"k": 1}
    assert payload["edges"] == [{"source": "a", "target": "b", "router": None}]


# ---------------------------------------------------------------- prompt
def test_render_substitutes_declared_vars_and_keeps_json_braces() -> None:
    template = PromptTemplate(
        text='你是{role}。输出格式：{"ok": true}，语言 {lang}。',
        variables={"role": "助手", "lang": "中文"},
    )
    rendered = template.render()
    assert "你是助手" in rendered
    assert '{"ok": true}' in rendered  # JSON 花括号原样保留
    assert "语言 中文" in rendered


def test_missing_declared_variable_is_reported_all_at_once() -> None:
    # None 表示「声明了但这个环境没有值」——空串是合法值，不能被当作缺失
    template = PromptTemplate(text="{a} 和 {b}", variables={"a": None, "b": None})
    with pytest.raises(PromptError) as caught:
        template.render()
    assert "a" in str(caught.value) and "b" in str(caught.value)


def test_undeclared_placeholders_are_listed_but_left_alone() -> None:
    template = PromptTemplate(text="{known} {typo}", variables={"known": "x"})
    assert template.render() == "x {typo}"
    assert template.undeclared == ("typo",)


def test_system_prompt_budget_truncates_with_marker() -> None:
    template = PromptTemplate(text="x" * 100, max_system_chars=20)
    rendered = template.render()
    assert len(rendered) <= 20
    assert rendered.endswith("已截断）")


def test_few_shots_are_messages_not_text() -> None:
    template = PromptTemplate(text="规则", examples=(FewShot(user="问", assistant="答"),))
    messages = template.messages("最后一问")
    assert [m.role for m in messages] == [
        Role.SYSTEM,
        Role.USER,
        Role.ASSISTANT,
        Role.USER,
    ]
    assert messages[1].text == "问"
    assert messages[2].text == "答"


# ---------------------------------------------------------------- memory
def _history(count: int) -> list[Message]:
    items: list[Message] = []
    for index in range(count):
        items.append(Message.user(f"u{index}"))
        items.append(Message.assistant(f"a{index}"))
    return items


def test_window_keeps_the_tail() -> None:
    trimmed = trim_history(_history(5), 3)
    # _history(5) = u0,a0,…,u4,a4；窗口取最后三条
    assert [message.text for message in trimmed] == ["a3", "u4", "a4"]


def test_window_never_starts_with_orphan_tool_message() -> None:
    history = [
        Message.user("u0"),
        Message.assistant("a0"),
        Message.tool_result("call-1", "工具输出"),
        Message.user("u1"),
        Message.assistant("a1"),
    ]
    trimmed = trim_history(history, 3)
    assert trimmed[0].role is not Role.TOOL


def test_window_with_only_tool_messages_falls_back_to_last_non_tool() -> None:
    history = [
        Message.user("u0"),
        Message.tool_result("c1", "t1"),
        Message.tool_result("c2", "t2"),
    ]
    trimmed = trim_history(history, 2)
    assert trimmed == (history[0],)


def test_summarizer_prepends_system_message() -> None:
    window = HistoryWindow(max_messages=2, summarizer=lambda dropped: f"摘要 {len(dropped)} 条")
    trimmed = window.trim(_history(4))
    assert trimmed[0].role is Role.SYSTEM
    assert "摘要 6 条" in trimmed[0].text
    assert len(trimmed) == 3  # 摘要 + 窗口内 2 条


def test_window_stats_reports_counts_only() -> None:
    stats = HistoryWindow(max_messages=2).stats(_history(4))
    assert stats["input"] == 8
    assert stats["output"] == 2
    assert stats["dropped"] == 6
    assert "u0" not in str(stats)  # 不暴露内容
