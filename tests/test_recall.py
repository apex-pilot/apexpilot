"""检索式注入：命中、窗口排除、预算、降级。

重点守四件事：不引入嵌入依赖也能工作、最近窗口不重复注入、超预算不产生半句话、
打分失败不能阻塞对话。
"""

from __future__ import annotations

import pytest

from apexpilot.agentkit import (
    Message,
    RecallHit,
    RecallResult,
    Role,
    ToolCall,
    default_scorer,
    recall_relevant,
)
from apexpilot.agentkit.recall import RECALL_PREFIX


def _history() -> list[Message]:
    """6 条历史：前 4 条是「早期」（会被检索），后 2 条在最近窗口内。"""
    return [
        Message.user("上线前必须把审计日志保留 90 天，这是合规要求。"),
        Message.assistant("已记录：审计日志保留 90 天。"),
        Message.user("另外压测要跑满 200 并发。"),
        Message.assistant("已记录：压测 200 并发。"),
        Message.user("现在还有什么没做完？"),
        Message.assistant("还剩压测。"),
    ]


# ---------------------------------------------------------------- 命中


def test_hits_the_earlier_message_matching_query() -> None:
    result = recall_relevant(_history(), "审计日志要保留多久？", keep_recent=2)

    assert isinstance(result, RecallResult)
    assert result.message is not None
    assert result.hits
    assert result.hits[0].index == 0
    assert result.hits[0].score > 0
    assert result.scanned == 4


def test_injected_message_is_assistant_with_prefix() -> None:
    """注入用 assistant + 固定前缀，**不用 system**：中途插 system 会被中转静默丢弃。"""
    result = recall_relevant(_history(), "审计日志要保留多久？", keep_recent=2)

    assert result.message is not None
    assert result.message.role is Role.ASSISTANT
    assert result.message.text.startswith(RECALL_PREFIX)


def test_injected_message_keeps_original_text_and_role() -> None:
    result = recall_relevant(_history(), "审计日志要保留多久？", keep_recent=2)

    assert result.message is not None
    body = result.message.text
    assert "审计日志保留 90 天" in body
    assert "[user]" in body
    assert "原话" in body


def test_more_relevant_takes_the_first_slot() -> None:
    history = [
        Message.user("审计日志保留 90 天。"),
        Message.user("日志的事以后再说，先说别的。"),
        Message.user("最近在忙什么？"),
    ]
    result = recall_relevant(history, "审计日志保留多久", keep_recent=1)

    assert result.hits
    assert result.hits[0].index == 0
    assert all(result.hits[0].score >= other.score for other in result.hits), (
        "命中的第一条必须是分最高的"
    )


def test_top_k_limits_injections() -> None:
    history = [
        Message.user("审计日志保留 90 天。"),
        Message.assistant("审计日志保留 90 天，已记录。"),
        Message.user("审计相关的要求还有什么？"),
        Message.user("闲聊结束"),
    ]
    result = recall_relevant(history, "审计日志保留", keep_recent=1, top_k=1)

    assert len(result.hits) == 1


def test_tool_calls_are_searchable() -> None:
    """工具调用会被摊平成 ``[调用 …]`` 文本，所以「调用过什么」也能被检索到。"""
    history = [
        Message.assistant(None, tool_calls=(ToolCall(id="c1", name="lookup_price", arguments={}),)),
        Message.user("刚才那个价格工具是怎么调的？"),
    ]
    result = recall_relevant(history, "lookup_price 工具", keep_recent=1)

    assert result.message is not None
    assert "lookup_price" in result.message.text


# ---------------------------------------------------------------- 窗口与阈值


def test_recent_window_is_not_searched() -> None:
    """最近几条本来就在上下文里，再注入一遍是纯重复 token。"""
    history = [
        Message.user("审计日志必须保留 90 天。"),
        Message.user("最近在忙什么？"),
    ]

    # keep_recent=1：那条相关消息还在窗口外，能检到
    assert recall_relevant(history, "审计日志保留", keep_recent=1).message is not None
    # keep_recent=2：窗口把两条都包住了，没有可检索的部分
    assert recall_relevant(history, "审计日志保留", keep_recent=2).message is None


def test_window_message_is_not_used_even_if_it_is_the_best_match() -> None:
    """最相关的那条恰好落在窗口内时，不得为了「凑一条」把它再注入一遍。"""
    history = [
        Message.user("完全无关的早期消息。"),
        Message.user("审计日志必须保留 90 天。"),
    ]
    result = recall_relevant(history, "审计日志保留", keep_recent=1)

    assert result.message is None
    assert result.scanned == 1


def test_keep_recent_zero_searches_everything() -> None:
    history = [Message.user("无关。"), Message.user("审计日志保留 90 天。")]
    result = recall_relevant(history, "审计日志保留", keep_recent=0)

    assert result.message is not None
    assert result.hits[0].index == 1


def test_min_score_filters_weak_matches() -> None:
    result = recall_relevant(_history(), "审计日志要保留多久？", keep_recent=2, min_score=1.0)

    assert result.message is None
    assert "阈值" in result.note


def test_no_match_is_a_normal_result() -> None:
    """没命中不是错误：大部分普通追问都不需要翻旧账。"""
    result = recall_relevant(_history(), "今天天气怎么样？", keep_recent=2)

    assert result.message is None
    assert result.hits == ()
    assert result.scanned == 4
    assert result.note


# ---------------------------------------------------------------- 预算是硬约束


def test_budget_too_small_returns_nothing_instead_of_truncating() -> None:
    """放不下就整条跳过——半句话比没有更糟。"""
    result = recall_relevant(_history(), "审计日志要保留多久？", keep_recent=2, max_chars=5)

    assert result.message is None
    assert "预算" in result.note


def test_budget_keeps_the_smaller_fragment_intact() -> None:
    long_text = "审计日志" + "保留策略细则" * 60
    history = [
        Message.user(long_text),
        Message.assistant("审计日志保留 90 天。"),
        Message.user("最近怎样？"),
    ]
    result = recall_relevant(history, "审计日志保留", keep_recent=1, max_chars=40)

    assert result.message is not None
    assert len(result.hits) == 1
    picked: RecallHit = result.hits[0]
    assert picked.index == 1, "超预算的长片段应被跳过，而不是截断后注入"
    assert picked.text in result.message.text, "注入的必须是完整原话"
    assert long_text not in result.message.text


# ---------------------------------------------------------------- 边界与降级


def test_empty_query_returns_none() -> None:
    result = recall_relevant(_history(), "   ", keep_recent=2)

    assert result.message is None
    assert "query 为空" in result.note


def test_empty_history_returns_none() -> None:
    result = recall_relevant([], "审计日志保留", keep_recent=2)

    assert result.message is None
    assert "没有历史" in result.note


def test_history_fully_inside_window_returns_none() -> None:
    result = recall_relevant(_history()[:2], "审计日志保留", keep_recent=6)

    assert result.message is None
    assert "窗口" in result.note
    assert result.scanned == 0


def test_custom_scorer_is_used() -> None:
    """要向量相似度就注入自己的打分器，SDK 不因此背上基建依赖。"""

    def only_second(_query: str, text: str) -> float:
        return 1.0 if "第二个" in text else 0.0

    history = [
        Message.user("第一个：审计日志保留 90 天。"),
        Message.user("第二个：压测跑满 200 并发。"),
        Message.user("收尾。"),
    ]
    result = recall_relevant(history, "随便什么", keep_recent=1, scorer=only_second)

    assert result.message is not None
    assert result.hits[0].index == 1


def test_scorer_failure_degrades_to_none() -> None:
    def boom(_query: str, _text: str) -> float:
        raise RuntimeError("嵌入服务连不上")

    result = recall_relevant(_history(), "审计日志保留", keep_recent=2, scorer=boom)

    assert result.message is None
    assert "打分失败" in result.note
    assert "嵌入服务连不上" in result.note
    assert result.scanned == 4


def test_history_is_not_mutated() -> None:
    history = _history()
    before = list(history)

    recall_relevant(history, "审计日志保留", keep_recent=2)

    assert history == before


def test_invalid_arguments_raise() -> None:
    with pytest.raises(ValueError, match="top_k"):
        recall_relevant(_history(), "x", top_k=0)
    with pytest.raises(ValueError, match="max_chars"):
        recall_relevant(_history(), "x", max_chars=0)
    with pytest.raises(ValueError, match="min_score"):
        recall_relevant(_history(), "x", min_score=1.5)
    with pytest.raises(ValueError, match="keep_recent"):
        recall_relevant(_history(), "x", keep_recent=-1)


def test_default_scorer_is_not_diluted_by_length() -> None:
    """覆盖率而不是 Jaccard：长片段不该因为「长」而输掉。"""
    short = default_scorer("审计日志", "审计日志")
    long = default_scorer("审计日志", "审计日志" + "无关内容" * 50)

    assert short == pytest.approx(1.0)
    assert long == pytest.approx(1.0)


def test_default_scorer_ignores_blank_text() -> None:
    assert default_scorer("审计日志", "") == 0.0
    assert default_scorer("", "审计日志") == 0.0
