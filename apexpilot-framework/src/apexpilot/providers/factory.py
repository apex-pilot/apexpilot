"""配置 → provider 的翻译层。

## 为什么放在 providers/

SDK 不内置任何具体供应商：端点、模型名、凭证都由宿主配置传入。但「手里是一份
配置字典时，该用哪个 provider 类、输入模态怎么映射成 ``ModelCapabilities``」
这段翻译是每个宿主都要写一遍的重复劳动，而且很容易写漏——漏传 ``capabilities``
就得到默认 ``supports_vision=False``，用户在配置里勾了多模态也发不出图片。

本模块只做**协议选择与能力声明**：不硬编码任何供应商，不碰网络，不读环境变量。

## 与 notDoing 的关系

``agentkit/agent-run`` 的 notDoing 是「不内置任何具体供应商实现」。本模块接受
任意 ``base_url`` / ``model``，换一家供应商只改配置、不改代码，因此不违背该边界。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from apexpilot.agentkit.model import ModelCapabilities, ModelProvider
from apexpilot.providers.anthropic import AnthropicProvider
from apexpilot.providers.openai_compat import OpenAICompatibleProvider

__all__ = ("DEFAULT_PROTOCOL", "capabilities_from_config", "provider_from_config")

#: 配置未声明 ``protocol`` 时的默认协议：OpenAI 兼容（多数供应商都用这套）。
DEFAULT_PROTOCOL = "openai"


#: 声明了这些模态即认为「能接受图片块」。``image_url`` 是历史写法，一并认。
_VISION_MODALITIES = frozenset({"image", "image_url"})


def capabilities_from_config(cfg: Mapping[str, Any]) -> ModelCapabilities:
    """按配置声明的输入模态推导能力。

    **必须显式传**：OpenAI 兼容 provider 默认 ``supports_vision=False``——它的
    注释写得很明确：本协议不保证视觉块被接受，声明支持却把块丢掉，会让上层误以为
    图真的传过去了。不传的话，图片块会在出站前被 provider 自己拒掉。
    """
    mods = {str(m).strip().lower() for m in (cfg.get("input_modalities") or [])}
    return ModelCapabilities(
        supports_tools=True,
        supports_streaming=True,
        supports_vision=bool(mods & _VISION_MODALITIES),
        supports_audio="audio" in mods,
        supports_video="video" in mods,
    )


def provider_from_config(cfg: Mapping[str, Any], *, vendor: str) -> ModelProvider:
    """配置 → provider。

    ``protocol`` 缺省按 OpenAI 兼容；``vendor`` 只影响 ``model_id`` 的展示（日志与
    计量归属），不影响协议行为。未知协议直接报错，不做「尽力而为」——猜错协议只会
    把配置错误表现成「所有模型都失败」。
    """
    protocol = str(cfg.get("protocol") or DEFAULT_PROTOCOL).strip().lower()
    capabilities = capabilities_from_config(cfg)
    if protocol == "anthropic":
        return AnthropicProvider(
            api_key=str(cfg.get("api_key") or ""),
            model=str(cfg["model"]),
            vendor=vendor,
            base_url=str(cfg.get("base_url") or "https://api.anthropic.com"),
            capabilities=capabilities,
            **{k: cfg[k] for k in ("max_tokens", "version") if k in cfg},
        )
    if protocol == DEFAULT_PROTOCOL:
        return OpenAICompatibleProvider(
            api_key=str(cfg.get("api_key") or ""),
            model=str(cfg["model"]),
            vendor=vendor,
            base_url=str(cfg.get("base_url") or "https://api.openai.com/v1"),
            capabilities=capabilities,
        )
    raise ValueError(
        f"未知的模型协议 {protocol!r}（候选 model={cfg.get('model')!r}）；可选 openai / anthropic"
    )
