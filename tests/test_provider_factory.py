"""配置 → provider 的翻译层。

两条判据：
1. 能力必须按 ``input_modalities`` 真的声明出来——漏了它，用户在配置里勾了
   多模态也发不出图片（provider 会在出站前拒掉图片块）。
2. 未知协议直接报错，不做「尽力而为」——猜错协议只会把配置错误表现成
   「所有模型都失败」。
"""

from __future__ import annotations

import pytest

from apexpilot.providers import (
    DEFAULT_PROTOCOL,
    capabilities_from_config,
    provider_from_config,
)
from apexpilot.providers.anthropic import AnthropicProvider
from apexpilot.providers.openai_compat import OpenAICompatibleProvider


def _cfg(**kw):
    base = {"model": "m", "api_key": "k", "base_url": "https://gw/v1"}
    base.update(kw)
    return base


def test_default_protocol_is_openai():
    assert DEFAULT_PROTOCOL == "openai"


def test_defaults_to_openai_compat_provider():
    provider = provider_from_config(_cfg(), vendor="v")
    assert isinstance(provider, OpenAICompatibleProvider)
    assert "m" in provider.model_id


def test_anthropic_protocol_selects_anthropic_provider():
    provider = provider_from_config(_cfg(protocol="anthropic"), vendor="v")
    assert isinstance(provider, AnthropicProvider)


def test_unknown_protocol_raises():
    with pytest.raises(ValueError, match="未知的模型协议"):
        provider_from_config(_cfg(protocol="grpc"), vendor="v")


def test_capabilities_follow_input_modalities():
    assert capabilities_from_config({"input_modalities": ["text", "image"]}).supports_vision is True
    assert capabilities_from_config({"input_modalities": ["text"]}).supports_vision is False
    assert capabilities_from_config({}).supports_vision is False
    assert capabilities_from_config({"input_modalities": ["text", "audio"]}).supports_audio is True


def test_image_url_alias_counts_as_vision():
    """``image_url`` 是历史写法，也要认作视觉模态。"""
    assert capabilities_from_config({"input_modalities": ["image_url"]}).supports_vision is True


def test_video_modality_maps_to_supports_video():
    assert capabilities_from_config({"input_modalities": ["text", "video"]}).supports_video is True
    assert capabilities_from_config({"input_modalities": ["text", "image"]}).supports_video is False


def test_provider_carries_declared_capabilities():
    provider = provider_from_config(_cfg(input_modalities=["text", "image"]), vendor="v")
    assert provider.capabilities.supports_vision is True
