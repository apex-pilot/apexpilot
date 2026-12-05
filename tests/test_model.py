"""模型抽象：流聚合、能力校验、请求形状校验。

核心断言是「流式与非流式只维护一套」——``ainvoke`` 必须与 ``astream`` 产出等价，
否则两条路径会长期各自漂移。
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Sequence

import pytest

from apexpilot.agentkit import (
    BaseModelProvider,
    ContentBlock,
    Message,
    ModelCapabilities,
    ModelCapabilityError,
    ModelChunk,
    ModelProvider,
    ModelResponse,
    ToolCall,
    Usage,
)


class _EchoProvider(BaseModelProvider):
    """假 provider：只实现 ``_astream``，用来验证基类的聚合与校验。"""

    def __init__(self, capabilities: ModelCapabilities | None = None) -> None:
        self._capabilities = capabilities or ModelCapabilities(supports_tools=True)

    @property
    def model_id(self) -> str:
        return "fake:echo"

    @property
    def capabilities(self) -> ModelCapabilities:
        return self._capabilities

    async def _astream(
        self, messages: Sequence[Any], *, tools: Sequence[Any] = (), **options: Any
    ) -> AsyncIterator[ModelChunk]:
        yield ModelChunk(delta_text="你")
        yield ModelChunk(delta_text="好")
        yield ModelChunk(delta_tool_calls=(ToolCall(id="c1", name="builtin.ping", arguments={}),))
        yield ModelChunk(usage=Usage(input_tokens=3, output_tokens=2), finish_reason="stop")


# ------------------------------------------------------------------- 流式聚合
async def test_ainvoke_aggregates_from_stream() -> None:
    response = await _EchoProvider().ainvoke([Message.user("hi")])
    assert response.message.text == "你好"
    assert len(response.tool_calls) == 1
    assert response.usage.total_tokens == 5
    assert response.finish_reason == "stop"


async def test_stream_yields_chunks_in_order() -> None:
    texts = [chunk.delta_text async for chunk in _EchoProvider().astream([Message.user("hi")])]
    assert texts == ["你", "好", "", ""]


async def test_ainvoke_without_text_gives_empty_text_message() -> None:
    class _OnlyTools(BaseModelProvider):
        @property
        def model_id(self) -> str:
            return "fake:tools"

        @property
        def capabilities(self) -> ModelCapabilities:
            return ModelCapabilities(supports_tools=True)

        async def _astream(self, messages, *, tools=(), **options):  # type: ignore[no-untyped-def]
            yield ModelChunk(delta_tool_calls=(ToolCall(id="c", name="builtin.ping"),))

    response = await _OnlyTools().ainvoke([Message.user("hi")])
    assert response.message.text == ""
    assert response.message.content == ()
    assert len(response.tool_calls) == 1


async def test_missing_usage_defaults_to_zero() -> None:
    class _NoUsage(BaseModelProvider):
        @property
        def model_id(self) -> str:
            return "fake:nousage"

        async def _astream(self, messages, *, tools=(), **options):  # type: ignore[no-untyped-def]
            yield ModelChunk(delta_text="x")

    response = await _NoUsage().ainvoke([Message.user("hi")])
    assert response.usage == Usage()


# ------------------------------------------------------------------- 能力校验
async def test_tools_rejected_when_model_does_not_support_them() -> None:
    """静默忽略工具会让上层以为工具真被调用了，所以必须报错。"""
    provider = _EchoProvider(ModelCapabilities(supports_tools=False))
    with pytest.raises(ModelCapabilityError):
        await provider.ainvoke([Message.user("hi")], tools=[{"name": "builtin.ping"}])


async def test_image_rejected_without_vision_support() -> None:
    provider = _EchoProvider(ModelCapabilities(supports_tools=True, supports_vision=False))
    message = Message.user("看图", ContentBlock.image("https://e/a.png"))
    with pytest.raises(ModelCapabilityError):
        await provider.ainvoke([message])


async def test_image_allowed_with_vision_support() -> None:
    provider = _EchoProvider(ModelCapabilities(supports_tools=True, supports_vision=True))
    message = Message.user("看图", ContentBlock.image("https://e/a.png"))
    response = await provider.ainvoke([message])
    assert response.message.text == "你好"


async def test_audio_rejected_without_audio_support() -> None:
    provider = _EchoProvider()
    message = Message.user("听", ContentBlock.audio("https://e/a.mp3"))
    with pytest.raises(ModelCapabilityError):
        await provider.ainvoke([message])


# --------------------------------------------------------------------------- 请求形状
async def test_empty_messages_rejected() -> None:
    with pytest.raises(ValueError):
        await _EchoProvider().ainvoke([])


async def test_serialized_messages_accepted() -> None:
    """会话历史常以 dict 存库，直接喂进来应当能工作。"""
    payload = Message.user("hi").to_dict()
    response = await _EchoProvider().ainvoke([payload])
    assert response.message.text == "你好"


async def test_non_message_items_rejected() -> None:
    with pytest.raises(TypeError):
        await _EchoProvider().ainvoke([123])  # type: ignore[list-item]


# --------------------------------------------------------------------------- 结构
def test_model_response_requires_assistant_message() -> None:
    with pytest.raises(ValueError):
        ModelResponse(message=Message.system("x"))


def test_usage_total_tokens() -> None:
    assert Usage(input_tokens=3, output_tokens=4).total_tokens == 7


def test_provider_protocol_is_satisfied_by_base_class() -> None:
    assert isinstance(_EchoProvider(), ModelProvider)


def test_capabilities_default_is_conservative() -> None:
    """默认不支持工具：宁可让实现方显式声明，也不要默认放行后误判。"""
    assert ModelCapabilities().supports_tools is False
