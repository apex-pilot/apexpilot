"""三包集成：用真实的 app + 注册表 + 假 provider 跑通一轮「对话 → 工具调用 → 回填 → 再答」。

单包测试各自通过不代表能拼起来。这里按 agent 实际的循环顺序走一遍，任何一个环节
的契约漂移（消息结构、Schema 形状、工具结果怎么回填）都会在这里暴露。

没有接真实供应商：适配器属于外挂实现，本层只验证抽象是否自洽。
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Sequence

from apexpilot.agentkit import (
    Agent,
    AgentLimits,
    BaseModelProvider,
    EventType,
    Message,
    ModelCapabilities,
    ModelChunk,
    ToolCall,
    ToolResult,
    register_tools,
    tool,
)
from apexpilot.kernel import Settings, create_app


@tool(id="module:demo.weather")
def weather(city: str, unit: str = "celsius") -> dict[str, Any]:
    """查城市天气。"""
    return {"city": city, "temperature": 21, "unit": unit}


class _ScriptedProvider(BaseModelProvider):
    """按脚本回答：第一轮发起工具调用，第二轮给出结论。"""

    def __init__(self) -> None:
        self.seen: list[Message] = []

    @property
    def model_id(self) -> str:
        return "fake:scripted"

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities(supports_tools=True)

    async def _astream(
        self, messages: Sequence[Any], *, tools: Sequence[Any] = (), **options: Any
    ) -> AsyncIterator[ModelChunk]:
        self.seen.extend(m for m in messages if isinstance(m, Message))
        has_tool_result = any(m.role.value == "tool" for m in messages)
        if not has_tool_result:
            yield ModelChunk(
                delta_tool_calls=(
                    ToolCall(id="c1", name="module_demo__weather", arguments={"city": "杭州"}),
                ),
                finish_reason="tool_calls",
            )
        else:
            yield ModelChunk(delta_text="杭州 21 度。", finish_reason="stop")


async def test_full_turn_with_one_tool_call() -> None:
    app = create_app(Settings(app_name="demo", env="test"))
    app.startup()

    specs = [weather]
    register_tools(app.ctx.tool_registry, specs)
    provider = _ScriptedProvider()

    # 第一轮：模型要求调用工具
    conversation = [Message.system("你是助手"), Message.user("杭州天气怎么样")]
    first = await provider.ainvoke(conversation, tools=[spec.schema() for spec in specs])
    assert len(first.tool_calls) == 1
    assert first.message.role.value == "assistant"

    # 执行工具：从注册表确认工具存在，用 spec 校验并调用
    call = first.tool_calls[0]
    by_name = {spec.name: spec for spec in specs}
    spec = by_name[call.name]
    assert app.ctx.tool_registry.has(spec.id)
    result: ToolResult = await spec.ainvoke(call.arguments, tool_call_id=call.id)
    assert result.ok
    assert result.value["city"] == "杭州"

    # 回填工具结果，第二轮得出最终答复
    conversation.append(first.message)
    conversation.append(
        Message.tool_result(result.tool_call_id or "", str(result.value), name=spec.name)
    )
    second = await provider.ainvoke(conversation, tools=[spec.schema() for spec in specs])
    assert second.message.text == "杭州 21 度。"

    app.shutdown()


async def test_tool_arguments_from_model_are_validated() -> None:
    """模型给错参数时必须在工具层被挡住，而不是进到业务函数里。"""
    spec = weather
    result = await spec.ainvoke({"city": 123})
    assert not result.ok
    assert "参数校验失败" in (result.error or "")


def test_schema_is_accepted_by_tool_list_shape() -> None:
    """给模型的工具描述必须只含 name/description/parameters，能直接进 tools 列表。"""
    schema = weather.schema()
    assert set(schema) == {"name", "description", "parameters"}
    assert schema["name"] == "module_demo__weather"
    assert schema["parameters"]["required"] == ["city"]
    assert schema["parameters"]["additionalProperties"] is False


async def test_message_history_survives_serialization_between_turns() -> None:
    """会话历史常以 JSON 存库再读回来，往返后必须还能继续这轮对话。"""
    app = create_app(Settings(app_name="demo2", env="test"))
    app.startup()
    register_tools(app.ctx.tool_registry, [weather])
    provider = _ScriptedProvider()

    history = [Message.user("杭州天气")]
    first = await provider.ainvoke(history, tools=[weather.schema()])
    call = first.tool_calls[0]
    result = await weather.ainvoke(call.arguments, tool_call_id=call.id)

    restored = [
        Message.from_dict(m.to_dict())
        for m in [*history, first.message, Message.tool_result(call.id, str(result.value))]
    ]
    second = await provider.ainvoke(restored, tools=[weather.schema()])
    assert second.message.text == "杭州 21 度。"
    app.shutdown()


async def test_agent_takes_over_the_manual_loop() -> None:
    """同一个场景，之前要手写「问模型 → 执行工具 → 回填 → 再问」，现在由 Agent 承担。

    这条测试是分层的证明：底座（message/tool/model）不变，编排逻辑从调用方收进框架。
    """
    agent = Agent(
        name="weather-helper",
        instructions="你是天气助手，回答前先查工具。",
        model=_ScriptedProvider(),
        tools=(weather,),
        limits=AgentLimits(max_steps=3),
    )
    result = await agent.run([Message.user("杭州天气怎么样")])

    assert result.message.text == "杭州 21 度。"
    assert result.steps == 2
    assert len(result.tool_results) == 1
    assert result.tool_results[0].ok
    # 事件流足以还原整个过程，供试验台与审计使用
    kinds = [event.type for event in result.events]
    assert kinds[0] is EventType.MODEL_START
    assert EventType.TOOL_CALL in kinds
    assert EventType.TOOL_RESULT in kinds
    assert kinds[-1] is EventType.FINAL
