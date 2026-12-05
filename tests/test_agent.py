"""单 agent：构造校验、ReAct 循环、预算、工具解析与失败回填、历史截断、事件流。

重点守卫四个容易出错的语义：

1. 超预算必须抛异常（静默截断会让上层以为任务完成）；
2. 工具失败必须回填并继续（可自愈的失败不该变成整轮失败）；
3. 工具名按扁平名解析（模型看到的就是扁平名）；
4. 历史截断不能留下孤立的 tool 消息（模型 API 会因此拒绝请求）。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator, Sequence

import pytest

from apexpilot.agentkit import (
    Agent,
    AgentBudgetExceededError,
    AgentError,
    AgentInputError,
    AgentLimits,
    BaseModelProvider,
    EventType,
    MemoryPolicy,
    Message,
    ModelCapabilities,
    ModelCapabilityError,
    ModelChunk,
    Role,
    ToolCall,
    Usage,
    tool,
)
from apexpilot.agentkit.agent import _trim


# --------------------------------------------------------------------- 夹具工具
@tool(id="module:demo.echo")
def echo_tool(text: str) -> dict[str, Any]:
    """原样回显。"""
    return {"text": text}


@tool(id="module:demo.boom")
def boom_tool() -> None:
    """总是失败。"""
    raise RuntimeError("后端不可用")


@tool(id="module:demo.slow")
async def slow_tool() -> str:
    await asyncio.sleep(0.05)
    return "slow"


@tool(id="module:demo.fast")
async def fast_tool() -> str:
    return "fast"


class _Script(BaseModelProvider):
    """按脚本逐个响应；脚本用完后一直返回文本。"""

    def __init__(self, script: Sequence[Sequence[ModelChunk]] = (), text: str = "完成") -> None:
        self._script = list(script)
        self._text = text
        self.calls: list[tuple[Message, ...]] = []

    @property
    def model_id(self) -> str:
        return "fake:script"

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities(supports_tools=True)

    async def _astream(
        self, messages: Sequence[Any], *, tools: Sequence[Any] = (), **options: Any
    ) -> AsyncIterator[ModelChunk]:
        self.calls.append(tuple(messages))
        if self._script:
            for chunk in self._script.pop(0):
                yield chunk
            return
        yield ModelChunk(delta_text=self._text, finish_reason="stop")


def _text(*parts: str, usage: Usage | None = None) -> list[ModelChunk]:
    chunks = [ModelChunk(delta_text=part) for part in parts]
    chunks.append(ModelChunk(usage=usage, finish_reason="stop"))
    return chunks


def _tool_calls(*calls: ToolCall, usage: Usage | None = None) -> list[ModelChunk]:
    chunks = [ModelChunk(delta_tool_calls=(call,)) for call in calls]
    chunks.append(ModelChunk(usage=usage, finish_reason="tool_calls"))
    return chunks


def _agent(provider: BaseModelProvider, **kwargs: Any) -> Agent:
    defaults: dict[str, Any] = {
        "name": "demo",
        "instructions": "你是助手",
        "model": provider,
        "tools": (echo_tool,),
    }
    defaults.update(kwargs)
    return Agent(**defaults)


# --------------------------------------------------------------------- 构造校验
def test_rejects_empty_name() -> None:
    with pytest.raises(AgentError):
        _agent(_Script(), name="  ")


def test_rejects_empty_instructions() -> None:
    with pytest.raises(AgentError):
        _agent(_Script(), instructions="")


def test_rejects_duplicate_tool_ids() -> None:
    with pytest.raises(AgentError):
        _agent(_Script(), tools=(echo_tool, echo_tool))


def test_rejects_flat_name_collision() -> None:
    """两个不同 id 压成模型函数名后相同，会导致调错工具。"""
    first = echo_tool
    second = tool(id="module_demo.echo")(lambda text: None)  # type: ignore[arg-type]
    with pytest.raises(AgentError) as excinfo:
        _agent(_Script(), tools=(first, second))
    assert "module_demo__echo" in str(excinfo.value)


def test_rejects_zero_steps() -> None:
    with pytest.raises(AgentError):
        _agent(_Script(), limits=AgentLimits(max_steps=0))


def test_rejects_non_positive_history_window() -> None:
    with pytest.raises(AgentError):
        _agent(_Script(), memory=MemoryPolicy(max_history_messages=0))


def test_tool_schemas_expose_flat_names() -> None:
    agent = _agent(_Script())
    assert [schema["name"] for schema in agent.tool_schemas()] == ["module_demo__echo"]


# --------------------------------------------------------------------- 单轮收敛
async def test_single_turn_without_tools() -> None:
    agent = _agent(_Script([_text("你", "好")]))
    result = await agent.run([Message.user("hi")])
    assert result.steps == 1
    assert result.message.text == "你好"
    assert result.message.role is Role.ASSISTANT


async def test_system_message_is_first_and_unique() -> None:
    provider = _Script([_text("ok")])
    agent = _agent(provider)
    await agent.run([Message.user("hi")])
    sent = provider.calls[0]
    assert sent[0].role is Role.SYSTEM
    assert sent[0].text == "你是助手"
    assert sent[0].name == "demo"
    assert sum(1 for message in sent if message.role is Role.SYSTEM) == 1


# --------------------------------------------------------------------- 多轮收敛
async def test_tool_call_then_converge() -> None:
    provider = _Script(
        [
            _tool_calls(ToolCall(id="c1", name="module_demo__echo", arguments={"text": "hi"})),
            _text("已经查到了"),
        ]
    )
    agent = _agent(provider)
    result = await agent.run([Message.user("查一下")])

    assert result.steps == 2
    assert result.message.text == "已经查到了"
    assert len(result.tool_results) == 1
    assert result.tool_results[0].ok
    assert result.tool_results[0].value == {"text": "hi"}


async def test_history_contains_assistant_call_and_tool_result() -> None:
    provider = _Script(
        [
            _tool_calls(ToolCall(id="c1", name="module_demo__echo", arguments={"text": "x"})),
            _text("ok"),
        ]
    )
    agent = _agent(provider)
    await agent.run([Message.user("hi")])

    second_round = provider.calls[1]
    roles = [message.role for message in second_round]
    assert Role.ASSISTANT in roles
    assert Role.TOOL in roles
    # 工具结果必须带 tool_call_id，否则结果对不回调用
    tool_message = next(message for message in second_round if message.role is Role.TOOL)
    assert tool_message.tool_call_id == "c1"


async def test_tool_result_is_serialized_as_json() -> None:
    """回填用 JSON 而不是 Python repr，模型对合法 JSON 的解析更稳。"""
    provider = _Script(
        [
            _tool_calls(ToolCall(id="c1", name="module_demo__echo", arguments={"text": "中文"})),
            _text("ok"),
        ]
    )
    agent = _agent(provider)
    await agent.run([Message.user("hi")])
    tool_message = next(m for m in provider.calls[1] if m.role is Role.TOOL)
    assert json.loads(tool_message.text) == {"text": "中文"}


# ------------------------------------------------------------------------- 预算
async def test_budget_exceeded_raises() -> None:
    endless = [
        _tool_calls(ToolCall(id=f"c{i}", name="module_demo__echo", arguments={"text": "x"}))
        for i in range(5)
    ]
    agent = _agent(_Script(endless), limits=AgentLimits(max_steps=2))
    with pytest.raises(AgentBudgetExceededError) as excinfo:
        await agent.run([Message.user("hi")])
    assert "未收敛" in str(excinfo.value)


async def test_budget_exceeded_emits_no_final_event() -> None:
    """先给「完成」再报错会让上层误判，所以异常路径不产 FINAL。"""
    endless = [
        _tool_calls(ToolCall(id=f"c{i}", name="module_demo__echo", arguments={"text": "x"}))
        for i in range(5)
    ]
    agent = _agent(_Script(endless), limits=AgentLimits(max_steps=2))
    events = []
    with pytest.raises(AgentBudgetExceededError):
        async for event in agent.astream([Message.user("hi")]):
            events.append(event)
    assert all(event.type is not EventType.FINAL for event in events)


# --------------------------------------------------------------------- 工具解析
async def test_resolves_raw_tool_id() -> None:
    """有些模型会原样回传工具 id 而不是扁平名。"""
    provider = _Script(
        [
            _tool_calls(ToolCall(id="c1", name="module:demo.echo", arguments={"text": "x"})),
            _text("ok"),
        ]
    )
    result = await _agent(provider).run([Message.user("hi")])
    assert result.tool_results[0].ok


async def test_unknown_tool_is_reported_back_and_loop_continues() -> None:
    """名字写错是可自愈错误：回填让模型改，而不是让整轮失败。"""
    provider = _Script(
        [
            _tool_calls(ToolCall(id="c1", name="module_demo__nope", arguments={})),
            _text("我换个工具"),
        ]
    )
    result = await _agent(provider).run([Message.user("hi")])

    assert result.steps == 2
    assert result.message.text == "我换个工具"
    assert not result.tool_results[0].ok
    assert "不存在" in (result.tool_results[0].error or "")
    assert "module_demo__echo" in (result.tool_results[0].error or "")


async def test_unknown_tool_error_filled_into_history() -> None:
    provider = _Script(
        [
            _tool_calls(ToolCall(id="c1", name="module_demo__nope", arguments={})),
            _text("ok"),
        ]
    )
    await _agent(provider).run([Message.user("hi")])
    tool_message = next(m for m in provider.calls[1] if m.role is Role.TOOL)
    assert "工具执行失败" in tool_message.text


# --------------------------------------------------------------------- 工具失败
async def test_tool_exception_does_not_break_loop() -> None:
    provider = _Script(
        [
            _tool_calls(ToolCall(id="c1", name="module_demo__boom", arguments={})),
            _text("工具挂了，我直接答"),
        ]
    )
    agent = _agent(provider, tools=(echo_tool, boom_tool))
    result = await agent.run([Message.user("hi")])

    assert result.steps == 2
    assert result.message.text == "工具挂了，我直接答"
    assert not result.tool_results[0].ok
    assert "RuntimeError" in (result.tool_results[0].error or "")


async def test_tool_validation_failure_filled_back() -> None:
    provider = _Script(
        [
            _tool_calls(ToolCall(id="c1", name="module_demo__echo", arguments={"text": 123})),
            _text("参数错了"),
        ]
    )
    result = await _agent(provider).run([Message.user("hi")])
    assert not result.tool_results[0].ok
    assert "参数校验失败" in (result.tool_results[0].error or "")


# --------------------------------------------------------------------- 历史截断
def _history() -> list[Message]:
    return [
        Message.user("q1"),
        Message.assistant(tool_calls=[ToolCall(id="c1", name="module_demo__echo")]),
        Message.tool_result("c1", "r1"),
        Message.user("q2"),
    ]


def test_trim_never_starts_with_tool_message() -> None:
    """截断后开头若是 tool 消息，模型 API 会因为找不到对应调用而拒绝。"""
    trimmed = _trim(_history(), 2)
    assert trimmed[0].role is not Role.TOOL


def test_trim_keeps_window_when_possible() -> None:
    trimmed = _trim(_history(), 3)
    assert [message.role for message in trimmed] == [Role.ASSISTANT, Role.TOOL, Role.USER]


def test_trim_falls_back_when_window_only_has_tool_messages() -> None:
    trimmed = _trim(_history(), 1)
    assert len(trimmed) == 1
    assert trimmed[0].role is not Role.TOOL


def test_trim_noop_without_limit() -> None:
    history = _history()
    assert _trim(history, None) == tuple(history)


# --------------------------------------------------------------------- 输入校验
async def test_rejects_empty_messages() -> None:
    with pytest.raises(AgentInputError):
        await _agent(_Script()).run([])


async def test_rejects_system_message_in_input() -> None:
    with pytest.raises(AgentInputError) as excinfo:
        await _agent(_Script()).run([Message.system("另一条系统提示")])
    assert "role=system" in str(excinfo.value)


async def test_rejects_non_message_items() -> None:
    with pytest.raises(AgentInputError):
        await _agent(_Script()).run([123])  # type: ignore[list-item]


async def test_accepts_serialized_messages() -> None:
    agent = _agent(_Script([_text("ok")]))
    result = await agent.run([Message.user("hi").to_dict()])
    assert result.message.text == "ok"


# ------------------------------------------------------------------------- 事件
async def test_event_sequence_for_plain_answer() -> None:
    agent = _agent(_Script([_text("你", "好")]))
    types = [event.type async for event in agent.astream([Message.user("hi")])]
    assert types == [
        EventType.MODEL_START,
        EventType.TEXT_DELTA,
        EventType.TEXT_DELTA,
        EventType.FINAL,
    ]


async def test_tool_events_are_emitted() -> None:
    provider = _Script(
        [
            _tool_calls(ToolCall(id="c1", name="module_demo__echo", arguments={"text": "x"})),
            _text("ok"),
        ]
    )
    events = [event async for event in _agent(provider).astream([Message.user("hi")])]
    types = [event.type for event in events]
    assert EventType.TOOL_CALL in types
    assert EventType.TOOL_RESULT in types
    assert types[-1] is EventType.FINAL


async def test_final_event_carries_message() -> None:
    events = [event async for event in _agent(_Script([_text("好")])).astream([Message.user("h")])]
    final = events[-1]
    assert final.type is EventType.FINAL
    assert final.message is not None
    assert final.message.text == "好"


async def test_run_matches_manual_stream_consumption() -> None:
    """run() 与手动消费 astream() 必须得到相同最终消息。"""

    def provider() -> _Script:
        return _Script(
            [
                _tool_calls(ToolCall(id="c1", name="module_demo__echo", arguments={"text": "x"})),
                _text("结论"),
            ]
        )

    result = await _agent(provider()).run([Message.user("hi")])

    manual: Message | None = None
    async for event in _agent(provider()).astream([Message.user("hi")]):
        if event.type is EventType.FINAL:
            manual = event.message
    assert manual == result.message


# --------------------------------------------------------------------- 用量与并发
async def test_usage_accumulated_across_steps() -> None:
    provider = _Script(
        [
            _tool_calls(
                ToolCall(id="c1", name="module_demo__echo", arguments={"text": "x"}),
                usage=Usage(10, 5),
            ),
            _text("ok", usage=Usage(7, 3)),
        ]
    )
    result = await _agent(provider).run([Message.user("hi")])
    assert result.usage == Usage(input_tokens=17, output_tokens=8)


async def test_parallel_tools_preserve_call_order() -> None:
    """并发时结果顺序仍按调用顺序，否则同一份对话两次运行会得到不同历史。"""
    provider = _Script(
        [
            _tool_calls(
                ToolCall(id="c1", name="module_demo__slow", arguments={}),
                ToolCall(id="c2", name="module_demo__fast", arguments={}),
            ),
            _text("ok"),
        ]
    )
    agent = _agent(
        provider,
        tools=(slow_tool, fast_tool),
        limits=AgentLimits(max_parallel_tools=2),
    )
    result = await agent.run([Message.user("hi")])
    assert [r.value for r in result.tool_results] == ["slow", "fast"]


def test_result_requires_assistant_message() -> None:
    from apexpilot.agentkit import AgentResult

    with pytest.raises(AgentError):
        AgentResult(message=Message.system("x"), steps=1, usage=Usage())


# ------------------------------------------------- 能力声明与流式入口（审计结论 1）
class _NoStreamProvider(BaseModelProvider):
    """只提供非流式能力：声明 ``supports_streaming=False``。"""

    @property
    def model_id(self) -> str:
        return "test/no-stream"

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities(supports_streaming=False)

    async def _astream(self, messages, *, tools=(), **options):
        yield ModelChunk(delta_text="好的")
        yield ModelChunk(usage=Usage(input_tokens=1, output_tokens=1), finish_reason="stop")


def test_run_works_when_the_model_declares_no_streaming() -> None:
    """非流式入口不该被流式能力拦住：模型只给非流式接口时 run 必须能用。"""
    agent = Agent(name="ns", instructions="简短回答。", model=_NoStreamProvider())

    result = asyncio.run(agent.run([Message.user("你好")]))

    assert result.message.text == "好的"


def test_astream_refuses_when_the_model_declares_no_streaming() -> None:
    """真流式入口必须明确拒绝，而不是把一条注定失败的流交给调用方。"""
    agent = Agent(name="ns", instructions="简短回答。", model=_NoStreamProvider())

    async def drain() -> None:
        async for _ in agent.astream([Message.user("你好")]):
            pass

    with pytest.raises(ModelCapabilityError, match="supports_streaming"):
        asyncio.run(drain())
