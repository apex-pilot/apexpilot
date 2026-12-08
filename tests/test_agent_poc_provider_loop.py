"""PoC：SDK 的 Agent + OpenAICompatibleProvider + ToolSpec 能否跑完一个完整循环。

这是「server 的 agent 实现替换为 SDK Agent」方案的第 1 步（见
``docs/实施/server-agents-替换为-SDK-Agent-方案.md``）。

用假 transport 而不是真 API：要验证的是**循环与工具往返**，不是某家模型的行为。
真 API 会把网络、配额、模型版本都变成变量，反而看不清循环本身对不对。

场景：模型第一轮要求调用 ``add(1, 2)``，第二轮根据工具结果给出答案。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from apexpilot.agentkit.agent import Agent, AgentLimits
from apexpilot.agentkit.message import Message
from apexpilot.agentkit.tool import tool
from apexpilot.providers.openai_compat import OpenAICompatibleProvider


def sse(*events: dict[str, Any], done: bool = True) -> list[bytes]:
    lines = [f"data: {json.dumps(event, ensure_ascii=False)}\n".encode() for event in events]
    if done:
        lines.append(b"data: [DONE]\n")
    return lines


@tool(id="builtin.add")
def add(a: int, b: int) -> int:
    """把两个数相加。"""
    return a + b


class FakeModel:
    """按轮次返回不同的 SSE：第 1 轮要工具，第 2 轮给答案。"""

    def __init__(self) -> None:
        self.rounds = 0
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, body: dict[str, Any]) -> Any:
        self.bodies.append(body)
        self.rounds += 1
        if self.rounds == 1:
            return iter(
                sse(
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_1",
                                            "type": "function",
                                            "function": {
                                                "name": "builtin__add",
                                                "arguments": '{"a": 1, "b": 2}',
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ]
                    }
                )
            )
        return iter(
            sse({"choices": [{"delta": {"content": "1+2 等于 3"}, "finish_reason": "stop"}]})
        )


@pytest.mark.asyncio
async def test_agent_runs_tool_then_answers() -> None:
    model = FakeModel()
    provider = OpenAICompatibleProvider(
        api_key="fake", model="fake-model", vendor="poc", transport=model
    )
    agent = Agent(
        name="poc",
        instructions="你是算术助手。",
        model=provider,
        tools=(add,),
        limits=AgentLimits(max_steps=5),
    )

    result = await agent.run([Message.user("1+2 等于几")])

    # 两轮：第一轮要工具，第二轮给答案
    assert result.steps == 2
    assert model.rounds == 2

    # 工具真的被执行了，且结果正确
    assert len(result.tool_results) == 1
    assert result.tool_results[0].ok is True
    assert result.tool_results[0].value == 3

    # 最终回复是 assistant
    assert result.message.role.value == "assistant"


@pytest.mark.asyncio
async def test_tool_result_is_fed_back_to_model() -> None:
    """第二轮请求里必须带上 tool 角色的消息——否则模型看不到工具返回了什么。

    这是替换 server 循环时最容易漏的一环：循环看着跑完了，其实模型在瞎猜。
    """
    model = FakeModel()
    provider = OpenAICompatibleProvider(
        api_key="fake", model="fake-model", vendor="poc", transport=model
    )
    agent = Agent(
        name="poc",
        instructions="你是算术助手。",
        model=provider,
        tools=(add,),
        limits=AgentLimits(max_steps=5),
    )
    await agent.run([Message.user("1+2 等于几")])

    second = model.bodies[1]["messages"]
    roles = [m["role"] for m in second]
    assert "tool" in roles, f"第二轮没有回填工具结果，实际角色序列: {roles}"

    # tool 消息里带着执行结果
    tool_msg = next(m for m in second if m["role"] == "tool")
    assert "3" in str(tool_msg.get("content"))


@pytest.mark.asyncio
async def test_tools_are_declared_in_request() -> None:
    """工具定义要出现在请求里，否则模型没法调。"""
    model = FakeModel()
    provider = OpenAICompatibleProvider(
        api_key="fake", model="fake-model", vendor="poc", transport=model
    )
    agent = Agent(
        name="poc",
        instructions="你是算术助手。",
        model=provider,
        tools=(add,),
        limits=AgentLimits(max_steps=5),
    )
    await agent.run([Message.user("1+2 等于几")])

    tools = model.bodies[0]["tools"]
    assert tools[0]["type"] == "function"
    assert tools[0]["function"]["name"] == "builtin__add"
    # schema 是从函数签名推导的，不是手写的
    assert set(tools[0]["function"]["parameters"]["properties"]) == {"a", "b"}
