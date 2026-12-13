"""``AnthropicProvider``（Anthropic Messages 协议，零依赖）的契约。

重点不在「能不能发请求」，而在四处**结构差异**——宿主自己写最容易错的地方：

* ``system`` 必须抽到顶层，塞进 messages 会被端点直接拒；
* SSE 是命名事件，不是统一的 ``choices[].delta``；
* ``tool_use`` 的参数叫 ``input``，工具声明叫 ``input_schema``；
* 同一轮的多个 ``tool_result`` 必须**合并**进同一条 user 消息。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from apexpilot.agentkit.message import Message, ToolCall
from apexpilot.agentkit.model import ModelError, ModelRateLimitedError
from apexpilot.providers.anthropic import AnthropicProvider

# ---------------------------------------------------------------------- 桩


class FakeSpec:
    def schema(self) -> dict[str, Any]:
        return {
            "name": "demo.add",
            "description": "两数相加",
            "parameters": {
                "type": "object",
                "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
                "required": ["a", "b"],
            },
        }


def sse(*events: dict[str, Any]) -> list[bytes]:
    return [f"data: {json.dumps(event, ensure_ascii=False)}\n".encode() for event in events]


def provider(events: Any = (), **kwargs: Any) -> tuple[AnthropicProvider, dict[str, Any]]:
    """注入 transport 的适配器；``captured`` 里能拿到真实的 url / headers / body。"""
    captured: dict[str, Any] = {}

    def transport(url: str, headers: Any, body: Any) -> Any:
        captured["url"] = url
        captured["headers"] = dict(headers)
        captured["body"] = body
        if isinstance(events, BaseException):
            raise events
        return iter(events)

    options: dict[str, Any] = {"api_key": "test-key", "transport": transport}
    options.update(kwargs)
    return AnthropicProvider(**options), captured


HELLO = [Message.user("hi")]


# -------------------------------------------------------------------- 基础


def test_model_id_and_credentials() -> None:
    adapter, _ = provider()
    assert adapter.model_id == "anthropic:claude-3-5-sonnet-latest"
    assert provider(vendor="acme", model="m")[0].model_id == "acme:m"

    with pytest.raises(ValueError, match="api_key"):
        AnthropicProvider(api_key="")
    with pytest.raises(ValueError, match="model"):
        AnthropicProvider(api_key="k", model=" ")
    # max_tokens 在这个协议里必填，所以装配期就要定下来
    with pytest.raises(ValueError, match="max_tokens"):
        AnthropicProvider(api_key="k", max_tokens=0)


def test_capabilities_do_not_pretend_multimodal() -> None:
    caps = provider()[0].capabilities
    assert caps.supports_tools is True
    assert caps.supports_streaming is True
    assert caps.supports_vision is False


# -------------------------------------------------------------------- 请求


async def test_system_goes_to_top_level_not_into_messages() -> None:
    """塞进 messages 会被端点直接拒 —— 这是最容易被写错的一处。"""
    adapter, captured = provider(
        sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"}})
    )
    history = [Message.system("你是助手"), Message.system("回答要短"), Message.user("hi")]
    [chunk async for chunk in adapter.astream(history)]

    body = captured["body"]
    assert body["system"] == "你是助手\n\n回答要短"  # 多个 system 合并
    assert all(message["role"] != "system" for message in body["messages"])
    assert body["messages"] == [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]


async def test_request_shape_headers_and_tool_schema() -> None:
    adapter, captured = provider(
        sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"}})
    )
    [chunk async for chunk in adapter.astream(HELLO, tools=(FakeSpec(),), temperature=0.3)]

    assert captured["url"] == "https://api.anthropic.com/v1/messages"
    assert captured["headers"]["x-api-key"] == "test-key"
    assert captured["headers"]["anthropic-version"] == "2023-06-01"
    assert captured["body"]["max_tokens"] == 4096
    assert captured["body"]["temperature"] == 0.3
    # 工具参数叫 input_schema，不是 parameters
    assert captured["body"]["tools"][0]["input_schema"]["required"] == ["a", "b"]
    assert "parameters" not in captured["body"]["tools"][0]


async def test_max_tokens_can_be_overridden_per_call() -> None:
    """构造参数给默认值，单次调用可以覆盖 —— 长短回答要能共存。"""
    adapter, captured = provider(
        sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"}}), max_tokens=100
    )
    [chunk async for chunk in adapter.astream(HELLO, max_tokens=7)]
    assert captured["body"]["max_tokens"] == 7


# ------------------------------------------------------------------ 多轮转换


async def test_tool_use_and_tool_results_are_converted() -> None:
    """assistant 的 tool_use 是 content block；tool 结果要变成 user 里的 tool_result。"""
    adapter, captured = provider(
        sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"}})
    )
    history = [
        Message.user("1+2"),
        Message.assistant(
            "我来算", tool_calls=(ToolCall(id="tu_1", name="demo.add", arguments={"a": 1}),)
        ),
        Message.tool_result("tu_1", "3"),
    ]
    [chunk async for chunk in adapter.astream(history)]

    messages = captured["body"]["messages"]
    assert messages[1]["role"] == "assistant"
    assert messages[1]["content"][0] == {"type": "text", "text": "我来算"}
    assert messages[1]["content"][1] == {
        "type": "tool_use",
        "id": "tu_1",
        "name": "demo.add",
        "input": {"a": 1},  # 是 input，不是 arguments
    }
    assert messages[2] == {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "3"}],
    }


async def test_parallel_tool_results_merge_into_one_user_message() -> None:
    """同一轮的两个 tool_result 必须合并：拆成两条会被判「找不到对应 tool_use」。"""
    adapter, captured = provider(
        sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"}})
    )
    history = [
        Message.user("查两个城市"),
        Message.assistant(
            None,
            tool_calls=(
                ToolCall(id="tu_a", name="weather", arguments={"city": "北京"}),
                ToolCall(id="tu_b", name="weather", arguments={"city": "上海"}),
            ),
        ),
        Message.tool_result("tu_a", "晴"),
        Message.tool_result("tu_b", "雨"),
    ]
    [chunk async for chunk in adapter.astream(history)]

    messages = captured["body"]["messages"]
    # user / assistant / user(合并两个 tool_result)
    assert len(messages) == 3
    blocks = messages[2]["content"]
    assert [block["tool_use_id"] for block in blocks] == ["tu_a", "tu_b"]
    assert all(block["type"] == "tool_result" for block in blocks)


async def test_tool_result_does_not_merge_into_plain_user_text() -> None:
    """普通用户文本后紧跟 tool_result 时不能合并 —— 那是两条语义不同的消息。"""
    adapter, captured = provider(
        sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"}})
    )
    history = [Message.user("你好"), Message.tool_result("tu_1", "3")]
    [chunk async for chunk in adapter.astream(history)]

    messages = captured["body"]["messages"]
    assert len(messages) == 2
    assert messages[0]["content"] == [{"type": "text", "text": "你好"}]
    assert messages[1]["content"][0]["type"] == "tool_result"


# ------------------------------------------------------------------ 流式解析


async def test_text_stream_and_tail_usage_with_stop_reason_mapping() -> None:
    events = sse(
        {
            "type": "message_start",
            "message": {"usage": {"input_tokens": 12}},
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "你"},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "好"},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 3},
        },
        {"type": "message_stop"},
    )
    chunks = [chunk async for chunk in provider(events)[0].astream(HELLO)]

    assert "".join(chunk.delta_text for chunk in chunks) == "你好"
    tail = chunks[-1]
    assert tail.usage is not None
    assert (tail.usage.input_tokens, tail.usage.output_tokens) == (12, 3)
    # end_turn 映射成上层习惯的 stop：上层只判一套口径
    assert tail.finish_reason == "stop"


async def test_usage_sums_cache_breakdown_into_input_tokens() -> None:
    """Anthropic 把输入拆三段，输入总量 = input + cache_read + cache_creation。

    只取第一段，命中缓存的长上下文会被算成「很小的输入」，上下文占用与命中率双错。
    """
    events = sse(
        {
            "type": "message_start",
            "message": {
                "usage": {
                    "input_tokens": 10,
                    "cache_read_input_tokens": 400,
                    "cache_creation_input_tokens": 90,
                }
            },
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "你"},
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 3},
        },
        {"type": "message_stop"},
    )
    tail = [chunk async for chunk in provider(events)[0].astream(HELLO)][-1]

    assert tail.usage is not None
    assert tail.usage.input_tokens == 500
    assert tail.usage.cache_read_tokens == 400
    assert tail.usage.cache_write_tokens == 90
    assert tail.usage.cache_miss_tokens == 100


async def test_tool_use_arguments_accumulate_then_emit_once() -> None:
    events = sse(
        {"type": "message_start", "message": {"usage": {"input_tokens": 5}}},
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "tool_use", "id": "tu_9", "name": "demo.add"},
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"a":'},
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": " 1}"},
        },
        {"type": "content_block_stop", "index": 1},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use"},
            "usage": {"output_tokens": 7},
        },
        {"type": "message_stop"},
    )
    chunks = [chunk async for chunk in provider(events)[0].astream(HELLO)]

    emitted = [chunk for chunk in chunks if chunk.delta_tool_calls]
    assert len(emitted) == 1  # 聚合后只发一片
    call = emitted[0].delta_tool_calls[0]
    assert (call.id, call.name, call.arguments) == ("tu_9", "demo.add", {"a": 1})
    # tool_use 映射成 tool_calls
    assert emitted[0].finish_reason == "tool_calls"


async def test_max_tokens_stop_reason_maps_to_length() -> None:
    events = sse(
        {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}},
    )
    tail = [chunk async for chunk in provider(events)[0].astream(HELLO)][-1]
    assert tail.finish_reason == "length"


async def test_broken_json_arguments_go_to_tool_layer() -> None:
    events = sse(
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "tool_use", "id": "tu_1", "name": "f"},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": "{oops"},
        },
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
    )
    chunks = [chunk async for chunk in provider(events)[0].astream(HELLO)]
    call = next(chunk for chunk in chunks if chunk.delta_tool_calls).delta_tool_calls[0]
    assert call.arguments == {"__raw_arguments__": "{oops"}


# ------------------------------------------------------------------ 失败语义


async def test_rate_limit_error_event_becomes_typed_error() -> None:
    """流内错误必须抛：当正常结束处理会让上层拿到半截回答还以为是成功。"""
    events = sse(
        {
            "type": "error",
            "error": {"type": "rate_limit_error", "message": "慢一点"},
        }
    )
    with pytest.raises(ModelRateLimitedError, match="慢一点"):
        [chunk async for chunk in provider(events)[0].astream(HELLO)]


async def test_unknown_error_event_is_a_model_error() -> None:
    events = sse({"type": "error", "error": {"type": "api_error", "message": "炸了"}})
    with pytest.raises(ModelError, match="api_error"):
        [chunk async for chunk in provider(events)[0].astream(HELLO)]


async def test_transport_failure_surfaces_unchanged() -> None:
    with pytest.raises(RuntimeError, match="连接被重置"):
        [chunk async for chunk in provider(RuntimeError("连接被重置"))[0].astream(HELLO)]


def test_module_is_zero_dependency() -> None:
    import sys

    assert "anthropic" not in sys.modules


async def test_zero_max_tokens_is_rejected_not_silently_defaulted() -> None:
    """0 是 falsy：写成 ``or`` 会静默退回默认值，调用方以为限制了 0。"""
    adapter, _ = provider(
        sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"}}), max_tokens=100
    )
    with pytest.raises(ValueError, match="max_tokens"):
        [chunk async for chunk in adapter.astream(HELLO, max_tokens=0)]
