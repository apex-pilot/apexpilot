"""``OpenAICompatibleProvider``（OpenAI 兼容协议，只用标准库）的契约。

这里不需要网络、不需要 ``openai`` 包：适配器的传输层可注入，测试直接喂 SSE 行。
覆盖的是**协议细节**——而这正是宿主自己写适配器时最容易写错的部分：

* ``tool_calls`` 的参数按 index 逐字符分片，拼错就是把半个 JSON 交给工具层；
* usage 必须``include_usage`` 才会出现，漏了配额统计永远是 0；
* 适配器不许自己重试，否则一次请求在账本上变成多次消耗。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from apexpilot.agentkit.message import Message, ToolCall
from apexpilot.providers import OpenAICompatibleProvider

# ---------------------------------------------------------------------- 桩


class FakeSpec:
    """最小工具声明：只提供 ``schema()``，与 ``ToolSpec`` 的形状一致。"""

    def __init__(self, name: str = "demo.add") -> None:
        self._name = name

    def schema(self) -> dict[str, Any]:
        return {
            "name": self._name,
            "description": "两数相加",
            "parameters": {
                "type": "object",
                "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
                "required": ["a", "b"],
            },
        }


def sse(*events: dict[str, Any], done: bool = True) -> list[bytes]:
    """把事件序列编成 SSE 行。"""
    lines = [f"data: {json.dumps(event, ensure_ascii=False)}\n".encode() for event in events]
    if done:
        lines.append(b"data: [DONE]\n")
    return lines


def provider(lines: Any, **kwargs: Any) -> OpenAICompatibleProvider:
    """注入 transport 的适配器：不碰网络，也不需要 API key 真的有用。"""

    def transport(_body: dict[str, Any]) -> Any:
        if isinstance(lines, BaseException):
            raise lines
        return iter(lines)

    options: dict[str, Any] = {"api_key": "test-key", "transport": transport}
    options.update(kwargs)
    return OpenAICompatibleProvider(**options)


HELLO = [Message.user("hi")]


# -------------------------------------------------------------------- 基础


async def test_model_id_reports_vendor_and_model() -> None:
    """默认 vendor 是 ``openai-compat`` —— 适配器不知道对面是谁，就如实这么报。"""
    assert provider([]).model_id == "openai-compat:gpt-4o-mini"
    # 接 DeepSeek 时显式给 vendor，计量里才会显示对面是谁
    assert (
        provider([], model="deepseek-chat", vendor="deepseek").model_id == "deepseek:deepseek-chat"
    )


async def test_capabilities_are_conservative_about_multimodal() -> None:
    """协议本身不保证视觉/音频：声明支持却把块丢掉，上层会以为多模态传过去了。"""
    caps = provider([]).capabilities
    assert caps.supports_tools is True
    assert caps.supports_streaming is True
    assert caps.supports_vision is False
    assert caps.supports_audio is False


def test_missing_credentials_or_model_is_rejected_early() -> None:
    with pytest.raises(ValueError, match="api_key"):
        OpenAICompatibleProvider(api_key="")
    with pytest.raises(ValueError, match="model"):
        OpenAICompatibleProvider(api_key="k", model="  ")


# -------------------------------------------------------------------- 流式


async def test_text_streams_then_tail_carries_usage_and_finish() -> None:
    lines = sse(
        {"choices": [{"delta": {"content": "你"}}]},
        {"choices": [{"delta": {"content": "好"}}]},
        {
            "choices": [{"delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        },
    )
    chunks = [chunk async for chunk in provider(lines).astream(HELLO)]

    assert "".join(chunk.delta_text for chunk in chunks) == "你好"
    tail = chunks[-1]
    assert tail.finish_reason == "stop"
    assert tail.usage is not None
    assert tail.usage.total_tokens == 5


async def test_usage_carries_cache_read_tokens() -> None:
    """命中缓存的量必须带出来，且两个字段名（OpenAI 嵌套 / DeepSeek 平铺）都要认。

    漏掉它，长上下文下「缓存命中率」永远是 0；而命中率正是首字延迟的主变量。
    """
    nested = sse(
        {
            "choices": [{"delta": {}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 5,
                "prompt_tokens_details": {"cached_tokens": 64},
            },
        },
    )
    tail = [chunk async for chunk in provider(nested).astream(HELLO)][-1]
    assert tail.usage is not None
    assert tail.usage.cache_read_tokens == 64
    assert tail.usage.cache_miss_tokens == 36

    # DeepSeek 的 OpenAI 兼容层不填 prompt_tokens_details，只给平铺字段
    flat = sse(
        {
            "choices": [{"delta": {}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 5,
                "prompt_cache_hit_tokens": 64,
            },
        },
    )
    tail = [chunk async for chunk in provider(flat).astream(HELLO)][-1]
    assert tail.usage is not None
    assert tail.usage.cache_read_tokens == 64


async def test_usage_without_cache_fields_reports_zero() -> None:
    """供应商没报缓存时如实记 0，不按输入量反推「假定全未命中」之外的东西。"""
    lines = sse(
        {
            "choices": [{"delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 1},
        },
    )
    tail = [chunk async for chunk in provider(lines).astream(HELLO)][-1]
    assert tail.usage.cache_read_tokens == 0
    assert tail.usage.cache_miss_tokens == 7


async def test_tool_calls_are_accumulated_by_index_then_emitted_once() -> None:
    """参数是逐字符 push 的：拼错就是把半个 JSON 交给工具层。"""
    lines = sse(
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "function": {"name": "demo.add", "arguments": '{"a":'},
                            }
                        ]
                    }
                }
            ]
        },
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": " 1}"}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    )
    chunks = [chunk async for chunk in provider(lines).astream(HELLO)]

    emitted = [chunk for chunk in chunks if chunk.delta_tool_calls]
    # 参数一凑齐就产出（派发方可以立即执行，不必等整个响应写完），
    # 所以这里按片收；上层聚合时跨片 extend 即可。
    assert len(emitted) == 1
    call = emitted[0].delta_tool_calls[0]
    assert call.id == "call_1"
    assert call.name == "demo.add"
    assert call.arguments == {"a": 1}


async def test_two_tool_calls_do_not_mix() -> None:
    """index 是归位依据：两个调用同时流式回来时不能串。"""
    lines = sse(
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "id": "c0", "function": {"name": "f0", "arguments": "{}"}},
                            {"index": 1, "id": "c1", "function": {"name": "f1", "arguments": "{}"}},
                        ]
                    }
                }
            ]
        },
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    )
    chunks = [chunk async for chunk in provider(lines).astream(HELLO)]

    calls = [c for chunk in chunks for c in chunk.delta_tool_calls]
    assert [call.name for call in calls] == ["f0", "f1"]


async def test_broken_json_arguments_are_handed_to_tool_layer() -> None:
    """参数不是合法 JSON 时不在这里抛：抛掉会让本轮已发生的调用全部白做。"""
    lines = sse(
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "c1",
                                "function": {"name": "f", "arguments": "{oops"},
                            }
                        ]
                    }
                }
            ]
        },
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    )
    chunks = [chunk async for chunk in provider(lines).astream(HELLO)]

    call = next(chunk for chunk in chunks if chunk.delta_tool_calls).delta_tool_calls[0]
    assert call.arguments == {"__raw_arguments__": "{oops"}


async def test_transport_failure_surfaces_unchanged() -> None:
    """传输层异常原样冒出：吞成 ModelError 会让上层以为可以重试。"""
    broken = provider(RuntimeError("连接被重置"))
    with pytest.raises(RuntimeError, match="连接被重置"):
        [chunk async for chunk in broken.astream(HELLO)]


# -------------------------------------------------------------------- 请求


async def test_payload_asks_for_usage_and_passes_tools_and_options() -> None:
    captured: dict[str, Any] = {}

    def transport(body: dict[str, Any]) -> Any:
        captured.update(body)
        return iter(sse({"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}))

    adapter = OpenAICompatibleProvider(
        api_key="k",
        model="m",
        vendor="v",
        transport=transport,
    )
    [chunk async for chunk in adapter.astream(HELLO, tools=(FakeSpec(),), temperature=0.2)]

    assert captured["model"] == "m"
    assert captured["stream"] is True
    # 不传这个，流里的 usage 恒为 0，配额统计就成了摆设
    assert captured["stream_options"] == {"include_usage": True}
    assert captured["tools"][0]["type"] == "function"
    assert captured["tools"][0]["function"]["name"] == "demo.add"
    assert captured["temperature"] == 0.2
    assert captured["messages"] == [{"role": "user", "content": "hi"}]


async def test_assistant_tool_calls_and_tool_results_round_trip() -> None:
    """多轮里最容易错的两类消息：assistant 带 tool_calls、tool 角色回填。"""
    captured: dict[str, Any] = {}

    def transport(body: dict[str, Any]) -> Any:
        captured.update(body)
        return iter(sse({"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}))

    adapter = OpenAICompatibleProvider(api_key="k", transport=transport)
    history = [
        Message.user("1+2"),
        Message.assistant(
            None, tool_calls=(ToolCall(id="c1", name="demo.add", arguments={"a": 1, "b": 2}),)
        ),
        Message.tool_result("c1", "3"),
    ]
    [chunk async for chunk in adapter.astream(history)]

    assistant = captured["messages"][1]
    assert assistant["role"] == "assistant"
    assert assistant["content"] is None
    assert assistant["tool_calls"][0]["id"] == "c1"
    assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {"a": 1, "b": 2}

    tool_message = captured["messages"][2]
    assert tool_message == {"role": "tool", "tool_call_id": "c1", "content": "3"}


async def test_empty_history_is_rejected_by_the_base_class() -> None:
    with pytest.raises(ValueError, match="messages"):
        [chunk async for chunk in provider([]).astream([])]


# ------------------------------------------------------------------ 依赖边界


def test_module_imports_without_any_third_party_package() -> None:
    """协议适配器只用标准库：核心 ``dependencies = []`` 不因为多了它而破。"""
    import importlib
    import sys

    module = importlib.import_module("apexpilot.providers.openai_compat")
    assert module.OpenAICompatibleProvider is OpenAICompatibleProvider
    # 没有任何 openai / httpx 之类的影子依赖被顺手拖进来
    assert "openai" not in sys.modules


# ------------------------------------------------------------------ 头与鉴权


def test_headers_default_to_bearer() -> None:
    assert provider([])._headers_of()["authorization"] == "Bearer test-key"


def test_api_key_header_replaces_bearer_for_azure() -> None:
    """Azure 不接受 Bearer 与 api-key 同时出现：给 api-key 就把 Bearer 拿掉。"""
    adapter = provider([], headers={"api-key": "azure-key", "api-version": "2024-06-01"})
    headers = adapter._headers_of()

    assert headers["api-key"] == "azure-key"
    assert "authorization" not in headers  # 两个都发会 401
    assert headers["api-version"] == "2024-06-01"


async def test_tool_call_emitted_as_soon_as_arguments_complete() -> None:
    """参数凑齐立刻产出，不等整个响应写完。

    write_file 这类工具的参数可能有好几 KB，等全文写完再执行会让用户多等一秒以上。
    判据是真能 json.loads：分片拼接过程中的半截参数解析必然失败，正好区分
    「还差一半」和「完整了」，不需要额外数括号。
    """

    def tool_delta(index: int, call_id: str, name: str, args: str) -> dict:
        return {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": index,
                                "id": call_id,
                                "function": {"name": name, "arguments": args},
                            }
                        ]
                    }
                }
            ]
        }

    lines = sse(
        # 第一个调用分两片拼参数，第二片到齐才算完整
        tool_delta(0, "c0", "write_file", '{"path": "a.py"'),
        tool_delta(0, "", "", ', "mode": "w"}'),
        # 第二个调用一次性给全
        tool_delta(1, "c1", "read_file", '{"path": "b.py"}'),
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    )
    chunks = [chunk async for chunk in provider(lines).astream(HELLO)]

    got = [(c.id, c.name, c.arguments) for ch in chunks for c in ch.delta_tool_calls]
    assert got == [
        ("c0", "write_file", {"path": "a.py", "mode": "w"}),
        ("c1", "read_file", {"path": "b.py"}),
    ]

    # 关键点：c0 在「参数补齐」那一刻就产出了，不是拖到末尾 tail 片才一起给。
    # 第一片参数不完整、什么都不产出，所以 chunks[0] 就是 c0 补齐后的那一片。
    produced = [i for i, ch in enumerate(chunks) if ch.delta_tool_calls]
    assert len(produced) == 2, f"两个调用应各自产出，实际 {produced}"
    assert [chunks[i].delta_tool_calls[0].name for i in produced] == ["write_file", "read_file"]
    # 末尾 tail 片不该再把已产出的调用重复给一遍（否则上层会执行两次）
    assert not chunks[-1].delta_tool_calls
