"""上下文组装测试（Q-26）。

三条门禁断言：
1. 给定预算，输出的 token **不超限**，且被丢的**必是低优先级**段；
2. 两次组装**字节级一致**（可缓存、可复现）；
3. 模板源不可用时报明确错误，**不返回空模板**。

余下是边界：P0 超预算、工具裁剪保持原序、历史截断不留孤儿 tool 消息。
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from apexpilot.agentkit.context import (
    ContextAssembler,
    ContextBudget,
    ContextOverflowError,
    DictTemplateSource,
    HeuristicCounter,
    Layer,
    Priority,
    PromptLibrary,
    TemplateNotFoundError,
    TemplateSourceError,
    count_message,
    count_tool,
)
from apexpilot.agentkit.message import Message

COUNTER = HeuristicCounter()


def history(count: int, *, text: str = "这是一条历史消息，内容中等长度。") -> tuple[Message, ...]:
    return tuple(Message.user(f"{text}{index}") for index in range(count))


def assemble(budget: int, layers: list[Layer], *, reserve_output: int = 0):
    assembler = ContextAssembler(ContextBudget(max_tokens=budget, reserve_output=reserve_output))
    return assembler.build(layers)


def minimal_layers() -> list[Layer]:
    return [
        Layer("system", Priority.P0, messages=(Message.system("你是助手。"),)),
        Layer("user", Priority.P0, messages=(Message.user("解释一下预算。"),)),
    ]


# ---------------------------------------------------------------- 计数


def test_counter_counts_cjk_by_char() -> None:
    """中文按字计（高估），英文按 4 字符计（低估一点无妨，中文场景才常爆预算）。"""
    assert COUNTER.count("中文四个字") == 5
    assert COUNTER.count("abcdefgh") == 2
    assert COUNTER.count("") == 0


def test_count_message_includes_overhead() -> None:
    message = Message.user("hi")
    assert count_message(message, COUNTER) == 4 + COUNTER.count("hi")


def test_count_tool_is_order_insensitive() -> None:
    """同一个 schema 换个键序不能算出不同 token 数，否则预算随字典序漂移。"""
    left = {"name": "a", "description": "b"}
    right = {"description": "b", "name": "a"}
    assert count_tool(left, COUNTER) == count_tool(right, COUNTER)


# ---------------------------------------------------------------- 门禁 1：不超限 + 丢的是低优先级


def test_drops_lowest_priority_first() -> None:
    layers = [
        *minimal_layers(),
        Layer("tools", Priority.P1, tools=({"name": "search", "description": "检索"},)),
        Layer("memory:p", Priority.P2, messages=(Message.system("用户在上海。"),), score=0.9),
        Layer("knowledge:huge", Priority.P2, messages=(Message.system("长" * 400),), score=0.1),
        Layer("history", Priority.P3, messages=history(20)),
    ]
    out = assemble(300, layers)

    assert out.tokens <= 300
    assert not out.over_budget
    # P0 一条都不能少
    assert [m.text for m in out.messages[:2]] == ["你是助手。", "解释一下预算。"]
    # 低分的知识段先被丢，高分的记忆段留着
    assert "knowledge:huge" in out.dropped
    assert "memory:p" not in out.dropped
    assert out.tools == ({"name": "search", "description": "检索"},)


def test_never_drops_p0_even_when_tight() -> None:
    """预算刚好够 P0 时，其他段全丢，P0 一条不少。"""
    layers = minimal_layers()
    p0 = sum(count_message(m, COUNTER) for layer in layers for m in layer.messages)
    out = assemble(p0, [*layers, Layer("history", Priority.P3, messages=history(5))])
    assert out.tokens == p0
    assert len(out.messages) == 2


def test_p0_overflow_raises() -> None:
    with pytest.raises(ContextOverflowError) as excinfo:
        assemble(10, minimal_layers())
    assert excinfo.value.code == "context_overflow"
    assert "配置问题" in str(excinfo.value)


def test_reserve_output_reduces_available_budget() -> None:
    layers = [*minimal_layers(), Layer("history", Priority.P3, messages=history(10))]
    with_reserve = assemble(200, layers, reserve_output=100)
    without = assemble(200, layers)
    assert with_reserve.tokens <= 100
    assert with_reserve.tokens <= without.tokens


def test_tools_trimmed_keep_original_order() -> None:
    """按 rank 裁，但留下的保持原顺序——重排会偷偷改掉模型对工具偏好的推断。"""
    tools = (
        {"name": "a", "description": "x" * 40},
        {"name": "b", "description": "x" * 40},
        {"name": "c", "description": "x" * 40},
    )
    # c 最常用
    assembler = ContextAssembler(
        ContextBudget(max_tokens=80),
        tool_rank=lambda tool: {"a": 0.0, "b": 1.0, "c": 2.0}[tool["name"]],
    )
    out = assembler.build([Layer("tools", Priority.P1, tools=tools)])
    names = [tool["name"] for tool in out.tools]
    assert names == sorted(names)  # 原顺序
    assert "c" in names  # 最常用的保住了
    assert out.traces[0].action in {"kept", "trimmed"}


def test_tool_layer_without_room_drops_all() -> None:
    layers = [
        *minimal_layers(),
        Layer("tools", Priority.P1, tools=({"name": "search", "description": "x" * 400},)),
    ]
    out = assemble(60, layers)
    assert out.tools == ()
    assert out.traces[-1].kept is False


# ---------------------------------------------------------------- 历史裁剪


def test_history_keeps_newest() -> None:
    messages = history(30)
    out = assemble(120, [*minimal_layers(), Layer("history", Priority.P3, messages=messages)])
    kept = [m for m in out.messages if m.role.value == "user" and m.text.startswith("这是一条")]
    assert kept
    # 保留的是尾部连续段
    assert kept == list(messages[len(messages) - len(kept) :])


def test_history_drops_orphan_tool_message() -> None:
    """截断点落在 tool 结果上时必须继续丢：没有配对 tool_call 的结果会被供应商拒绝。"""
    messages = (
        Message.user("查一下天气"),
        Message.assistant("", tool_calls=[]),
        Message.tool_result("call-1", "晴，25 度" + "。" * 200),
    )
    out = assemble(30, [Layer("history", Priority.P3, messages=messages)])
    assert all(m.role.value != "tool" for m in out.messages)


def test_history_layer_with_all_too_large_is_marked_empty() -> None:
    out = assemble(60, [Layer("history", Priority.P3, messages=(Message.user("长" * 500),))])
    assert out.messages == ()
    assert out.traces[0].kept is False


# ---------------------------------------------------------------- 门禁 2：字节级一致


def test_build_is_byte_identical() -> None:
    layers = [
        *minimal_layers(),
        Layer("tools", Priority.P1, tools=({"name": "search"}, {"name": "calc"})),
        Layer("memory:a", Priority.P2, messages=(Message.system("记忆一"),), score=0.5),
        Layer("memory:b", Priority.P2, messages=(Message.system("记忆二"),), score=0.5),
        Layer("history", Priority.P3, messages=history(8)),
    ]
    first = assemble(200, layers)
    second = assemble(200, layers)

    dump = lambda out: json.dumps(  # noqa: E731 - 测试里的临时序列化
        {
            "messages": [m.to_dict() for m in out.messages],
            "tools": list(out.tools),
            "tokens": out.tokens,
            "traces": [
                (t.name, t.priority.name, t.tokens, t.kept, t.action) for t in out.traces
            ],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    assert dump(first) == dump(second)


def test_equal_scores_keep_input_order() -> None:
    """同分时按输入顺序取舍，否则"丢哪条"取决于排序实现的细节。"""
    layers = [
        Layer("m1", Priority.P2, messages=(Message.system("甲" * 20),), score=0.5),
        Layer("m2", Priority.P2, messages=(Message.system("乙" * 20),), score=0.5),
    ]
    out = assemble(40, layers)
    assert len(out.messages) == 1
    assert [t.name for t in out.traces if t.kept] == ["m1"]


# ---------------------------------------------------------------- 台账


def test_explain_names_what_was_dropped() -> None:
    out = assemble(
        100,
        [
            *minimal_layers(),
            Layer("memory:profile", Priority.P2, messages=(Message.system("长" * 300),)),
        ],
    )
    text = out.explain()
    assert "memory:profile[P2] dropped" in text
    assert "整条丢弃" in text


def test_traces_follow_input_order_not_priority() -> None:
    layers = [
        Layer("history", Priority.P3, messages=history(2)),
        Layer("system", Priority.P0, messages=(Message.system("s"),)),
    ]
    out = assemble(200, layers)
    assert [t.name for t in out.traces] == ["history", "system"]
    # 但输出消息顺序仍按输入：历史在前、system 在后（调用方自己保证语义顺序）
    assert out.messages[-1].text == "s"


# ---------------------------------------------------------------- 参数校验


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_tokens": 0},
        {"max_tokens": 10, "reserve_output": -1},
        {"max_tokens": 10, "reserve_output": 10},
    ],
)
def test_budget_validation(kwargs: dict) -> None:
    """非法预算在**构造**就失败：等到组装时才发现，已经被包在别的错误里了。"""
    with pytest.raises(ValueError):
        ContextBudget(**kwargs)


def test_layer_requires_name() -> None:
    with pytest.raises(ValueError):
        Layer("  ", Priority.P0)


def test_layer_rejects_mixed_payload() -> None:
    with pytest.raises(ValueError, match="同时带"):
        Layer("mix", Priority.P1, messages=(Message.user("x"),), tools=({"name": "a"},))


def test_layer_is_immutable_tuple() -> None:
    layer = Layer("h", Priority.P3, messages=[Message.user("x")])  # type: ignore[arg-type]
    assert isinstance(layer.messages, tuple)


# ---------------------------------------------------------------- 门禁 3：模板源


def test_template_missing_raises_not_empty() -> None:
    library = PromptLibrary(DictTemplateSource({"greet": "你好 {name}"}))
    assert library.render("greet", name="小明") == "你好 小明"
    with pytest.raises(TemplateNotFoundError) as excinfo:
        library.get("nope")
    assert "nope" in str(excinfo.value)


def test_template_blank_is_treated_as_missing() -> None:
    """空模板会表现成"模型突然不听指令"，必须当成缺失。"""
    library = PromptLibrary(DictTemplateSource({"greet": "   "}))
    with pytest.raises(TemplateNotFoundError):
        library.get("greet")


def test_template_source_failure_is_distinct() -> None:
    class Broken:
        def get(self, template_id: str):
            raise RuntimeError("数据库连不上")

    library = PromptLibrary(Broken())
    with pytest.raises(TemplateSourceError) as excinfo:
        library.get("greet")
    assert excinfo.value.code == "template_source_unavailable"
    assert "数据库连不上" in str(excinfo.value)


def test_library_builds_system_message() -> None:
    library = PromptLibrary(DictTemplateSource({"persona": "你是 {role}。"}))
    message = library.system("persona", role="审稿人")
    assert message.role.value == "system"
    assert message.text == "你是 审稿人。"


def test_template_source_protocol_rejects_object_without_get() -> None:
    with pytest.raises(TypeError):
        PromptLibrary(object())  # type: ignore[arg-type]


def test_budget_with_reserve_keeps_headroom() -> None:
    """reserve_output 的语义：留给模型输出，不能被输入吃掉。"""
    budget = ContextBudget(max_tokens=1000, reserve_output=400)
    assert budget.available == 600
    assert replace(budget, reserve_output=0).available == 1000
