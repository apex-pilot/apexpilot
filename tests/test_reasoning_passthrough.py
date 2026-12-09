"""思考内容（reasoning_content）的解析与回传。

DeepSeek-R1 / Qwen3 思考模式 / Kimi K2 这些模型有两条要求：
1. 流里的 delta.reasoning_content 要能取出来（给前端展示「思考中」）
2. 下一轮把上一轮 assistant 的思考内容原样带回去，否则直接 400

以前这两件事只有宿主的 LangChain 子类在做，SDK 完全没处理。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from apexpilot.agentkit.message import Message
from apexpilot.providers.openai_compat import OpenAICompatibleProvider, _to_openai


def sse(*events: dict[str, Any]) -> list[bytes]:
    lines = [f"data: {json.dumps(e, ensure_ascii=False)}\n".encode() for e in events]
    lines.append(b"data: [DONE]\n")
    return lines


def delta_chunk(**delta: Any) -> dict[str, Any]:
    return {"choices": [{"delta": delta}]}


class TestParse:
    @pytest.mark.asyncio
    async def test_reasoning_extracted(self):
        events = sse(delta_chunk(reasoning_content="先想"), delta_chunk(content="再答"))
        p = OpenAICompatibleProvider(
            api_key="k", model="m", vendor="v", transport=lambda _b: iter(events)
        )
        chunks = [c async for c in p.astream([Message.user("hi")])]
        assert [c.delta_reasoning for c in chunks if c.delta_reasoning] == ["先想"]
        assert [c.delta_text for c in chunks if c.delta_text] == ["再答"]

    @pytest.mark.asyncio
    async def test_reasoning_and_text_in_same_chunk(self):
        """同一片既有思考又有正文时两个字段都要保留。"""
        events = sse(delta_chunk(reasoning_content="想", content="答"))
        p = OpenAICompatibleProvider(
            api_key="k", model="m", vendor="v", transport=lambda _b: iter(events)
        )
        chunks = [c async for c in p.astream([Message.user("hi")])]
        got = [c for c in chunks if c.delta_reasoning or c.delta_text]
        assert len(got) == 1
        assert got[0].delta_reasoning == "想"
        assert got[0].delta_text == "答"


class TestPassthrough:
    def test_assistant_reasoning_sent_back(self):
        m = Message.assistant("答", meta={"reasoning_content": "上一轮的思考"})
        assert _to_openai(m)["reasoning_content"] == "上一轮的思考"

    def test_assistant_with_tool_calls_keeps_reasoning(self):
        from apexpilot.agentkit.message import ToolCall

        m = Message(
            role="assistant", content=(), tool_calls=(ToolCall(id="c1", name="t", arguments={}),),
            meta={"reasoning_content": "决定调工具"},
        )
        out = _to_openai(m)
        assert out["reasoning_content"] == "决定调工具"
        assert out["tool_calls"][0]["id"] == "c1"

    def test_no_reasoning_means_no_key(self):
        """普通消息不该凭空多一个空键——有些供应商对未知字段报错。"""
        assert "reasoning_content" not in _to_openai(Message.assistant("答"))
        assert "reasoning_content" not in _to_openai(Message.user("问"))

    def test_user_meta_reasoning_ignored(self):
        """只有 assistant 的思考内容该回传，用户消息上的同名 meta 是脏数据。"""
        m = Message.user("问", meta={"reasoning_content": "不该回传"})
        assert "reasoning_content" not in _to_openai(m)


class TestAgentLoop:
    """Agent 跑两轮时，第一轮的思考内容必须出现在第二轮的请求体里。"""

    @pytest.mark.asyncio
    async def test_reasoning_survives_into_next_round(self):
        from apexpilot.agentkit.agent import Agent, AgentLimits
        from apexpilot.agentkit.tool import tool

        @tool
        def ping() -> str:
            """探针。"""
            return "pong"

        bodies: list[dict] = []

        def transport(body: dict) -> Any:
            bodies.append(body)
            if len(bodies) == 1:
                return iter(
                    sse(
                        delta_chunk(reasoning_content="我先想想要不要调工具"),
                        {
                            "choices": [
                                {
                                    "delta": {
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": "c1",
                                                "type": "function",
                                                "function": {"name": "ping", "arguments": "{}"},
                                            }
                                        ]
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ]
                        },
                    )
                )
            return iter(sse(delta_chunk(content="好了")))

        provider = OpenAICompatibleProvider(
            api_key="k", model="m", vendor="v", transport=transport
        )
        agent = Agent(
            name="thinker", instructions="t", model=provider, tools=(ping,),
            limits=AgentLimits(max_steps=4),
        )
        await agent.run([Message.user("探一下")])

        assert len(bodies) == 2
        assistant_msgs = [m for m in bodies[1]["messages"] if m.get("role") == "assistant"]
        assert assistant_msgs, "第二轮请求里应当有第一轮的 assistant 消息"
        assert assistant_msgs[0].get("reasoning_content") == "我先想想要不要调工具"

    @pytest.mark.asyncio
    async def test_reasoning_event_emitted(self):
        """思考增量要以独立事件发出去，前端才能和正文分开折叠。"""
        from apexpilot.agentkit.agent import Agent, AgentLimits

        events = sse(delta_chunk(reasoning_content="思考中"), delta_chunk(content="答"))
        provider = OpenAICompatibleProvider(
            api_key="k", model="m", vendor="v", transport=lambda _b: iter(events)
        )
        agent = Agent(
            name="t", instructions="i", model=provider, tools=(),
            limits=AgentLimits(max_steps=2),
        )
        seen: list[str] = []
        async for ev in agent.astream([Message.user("hi")]):
            if ev.type.value == "reasoning_delta":
                seen.append(ev.text)
        assert seen == ["思考中"]
