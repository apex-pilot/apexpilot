"""上下文压缩：降级、切分边界、不改入参、缓存，以及「默认关」。

重点守四件事：摘要失败不能让对话崩、不能拆散工具调用对、不能改调用方数据、
不打开时行为与旧版一致。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, AsyncIterator, Sequence

import pytest

from apexpilot.agentkit import (
    Agent,
    AgentError,
    BaseModelProvider,
    MemoryPolicy,
    Message,
    ModelCapabilities,
    ModelChunk,
    Role,
    SummaryCache,
    ToolCall,
    Usage,
    compress_history,
)
from apexpilot.agentkit.compress import SUMMARY_PREFIX


class _Model(BaseModelProvider):
    """可控的摘要模型：能正常返回、能抛错、能睡（模拟超时），并记录调用次数。"""

    def __init__(
        self,
        text: str = "用户要求了若干事项；已确定方案 A。",
        *,
        error: Exception | None = None,
        delay: float = 0.0,
    ) -> None:
        self._text = text
        self._error = error
        self._delay = delay
        self.calls = 0
        self.received: list[tuple[Message, ...]] = []

    @property
    def model_id(self) -> str:
        return "fake:compress"

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities(supports_tools=True)

    async def _astream(
        self, messages: Sequence[Any], *, tools: Sequence[Any] = (), **options: Any
    ) -> AsyncIterator[ModelChunk]:
        self.calls += 1
        self.received.append(tuple(messages))  # type: ignore[arg-type]
        if self._error is not None:
            raise self._error
        if self._delay:
            await asyncio.sleep(self._delay)
        yield ModelChunk(delta_text=self._text, usage=Usage(), finish_reason="stop")


def _turn(index: int) -> list[Message]:
    return [Message.user(f"问题 {index}"), Message.assistant(f"回答 {index}")]


def _history(turns: int) -> list[Message]:
    out: list[Message] = []
    for index in range(turns):
        out.extend(_turn(index))
    return out


def _has_orphan_tool(messages: Sequence[Message]) -> bool:
    """保留段里是否存在「孤立 tool 结果」（前面没有带 tool_calls 的 assistant）。"""
    for index, message in enumerate(messages):
        if message.role is not Role.TOOL:
            continue
        cursor = index - 1
        while cursor >= 0 and messages[cursor].role is Role.TOOL:
            cursor -= 1
        if cursor < 0 or not messages[cursor].tool_calls:
            return True
    return False


async def _compress(history: Sequence[Message], model: _Model, **kwargs: Any) -> Any:
    params: dict[str, Any] = {
        "model": model,
        "threshold": 4,
        "keep_recent": 2,
        "timeout": 5.0,
    }
    params.update(kwargs)
    return await compress_history(history, **params)


# ------------------------------------------------------------------ 触发与成功
async def test_below_threshold_passes_through() -> None:
    history = _history(2)
    model = _Model()
    result = await _compress(history, model, threshold=100)
    assert result.messages == tuple(history)
    assert result.used_model is False
    assert model.calls == 0


async def test_summarizes_when_over_threshold() -> None:
    history = _history(4)  # 8 条
    model = _Model(text="用户在推进方案 A。")
    result = await _compress(history, model)

    assert result.used_model is True
    assert result.summarized == 6
    assert len(result.messages) == 3  # 摘要 + 最近两条
    head = result.messages[0]
    assert head.role is Role.ASSISTANT
    assert SUMMARY_PREFIX in (head.content[0].text or "")
    assert "方案 A" in (head.content[0].text or "")


async def test_summary_message_is_not_system() -> None:
    """用 assistant 而不是 system：中途插 system 会被多数中转拒掉或静默忽略。"""
    result = await _compress(_history(4), _Model())
    assert result.messages[0].role is Role.ASSISTANT


# ------------------------------------------------------------------ 降级路径
async def test_model_error_degrades_to_truncation() -> None:
    history = _history(4)
    model = _Model(error=RuntimeError("上游 503"))
    result = await _compress(history, model)

    assert result.used_model is False
    assert result.summarized == 0
    assert "降级" in result.note
    assert "RuntimeError" in result.note
    # 降级结果仍然可用：就是最近两条
    assert result.messages == tuple(history[-2:])


async def test_empty_summary_degrades() -> None:
    """空摘要比没有更糟：会让模型以为早期什么都没发生。"""
    result = await _compress(_history(4), _Model(text="   "))
    assert result.used_model is False
    assert "为空" in result.note


async def test_timeout_degrades_and_returns_fast() -> None:
    model = _Model(delay=1.0)
    started = time.perf_counter()
    result = await _compress(_history(4), model, timeout=0.05)
    elapsed = time.perf_counter() - started

    assert result.used_model is False
    assert "超时" in result.note
    assert elapsed < 0.5, f"超时没有生效，实际耗时 {elapsed:.2f}s"


# ------------------------------------------------------------------ 切分边界
async def test_does_not_split_tool_pairs() -> None:
    """保留段里不能出现孤立 tool 结果。"""
    history: list[Message] = [
        Message.user("第一问"),
        Message.assistant("答一"),
        Message.user("查一下"),
        Message.assistant(None, tool_calls=(ToolCall(id="c1", name="lookup", arguments={}),)),
        Message.tool_result("c1", "结果"),
        Message.assistant("查到了"),
        Message.user("继续"),
        Message.assistant("好的"),
    ]
    result = await _compress(history, _Model(), threshold=4, keep_recent=2)
    assert not _has_orphan_tool(result.messages), "保留段里出现了孤立 tool 结果"


async def test_kept_segment_starts_with_user() -> None:
    result = await _compress(_history(6), _Model(), threshold=4, keep_recent=3)
    tail = result.messages[1:]  # 第 0 条是摘要
    assert tail[0].role is Role.USER


# ------------------------------------------------------------------ 不改入参
async def test_does_not_mutate_input() -> None:
    history = _history(4)
    snapshot = list(history)
    await _compress(history, _Model())
    assert history == snapshot
    assert len(history) == 8


# ------------------------------------------------------------------ 缓存
async def test_cache_hit_avoids_second_model_call() -> None:
    cache = SummaryCache()
    model = _Model()
    first = await _compress(_history(4), model, cache=cache)
    second = await _compress(_history(4), model, cache=cache)

    assert first.used_model is True
    assert second.cached is True
    assert second.used_model is False
    assert model.calls == 1, "同一前缀不该重复调模型"
    assert second.messages[0].content[0].text == first.messages[0].content[0].text


async def test_changed_prefix_misses_cache() -> None:
    cache = SummaryCache()
    model = _Model()
    await _compress(_history(4), model, cache=cache)
    changed = _history(4)
    changed[0] = Message.user("换一个问题")
    await _compress(changed, model, cache=cache)
    assert model.calls == 2


def test_summary_cache_evicts_oldest() -> None:
    cache = SummaryCache(capacity=2)
    cache.put("a", "1")
    cache.put("b", "2")
    cache.put("c", "3")
    assert cache.get("a") is None
    assert cache.get("c") == "3"


# ------------------------------------------------------------------ Agent 集成
def test_summarize_is_off_by_default() -> None:
    assert MemoryPolicy().summarize is False


async def test_agent_without_summarize_calls_model_once() -> None:
    model = _Model()
    agent = Agent(name="c", instructions="你是助手", model=model)
    await agent.run(_history(6))
    assert model.calls == 1, "默认不该为摘要多调一次模型"


async def test_agent_puts_summary_into_context() -> None:
    model = _Model(text="用户在做压测。")
    agent = Agent(
        name="c",
        instructions="你是助手",
        model=model,
        memory=MemoryPolicy(summarize=True, summarize_threshold=4, summarize_keep_recent=2),
    )
    await agent.run(_history(4))

    assert model.calls == 2, "一次摘要 + 一次主调用"
    main_prompt = model.received[1]
    assert any(
        SUMMARY_PREFIX in (block.text or "")
        for message in main_prompt
        for block in message.content
    ), "摘要没有进到模型上下文里"
    assert main_prompt[0].role is Role.SYSTEM


def test_agent_rejects_impossible_policy() -> None:
    with pytest.raises(AgentError, match="必须小于"):
        Agent(
            name="c",
            instructions="你是助手",
            model=_Model(),
            memory=MemoryPolicy(summarize=True, summarize_threshold=4, summarize_keep_recent=4),
        )
