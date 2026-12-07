"""模型装配：有钥匙就用真模型，没钥匙用脚本模型跑通全流程。

为什么允许「假模型」跑：样板要证明的是**编排 + 中断 + 恢复**这条链路，
工具调用本身是真的（见 ``tools.run_dimension``），只有「拆任务」和「说结论」
这两句自然语言依赖模型。所以没配 key 时流程仍然完整，只是措辞固定。

真模型走内置的 OpenAI 兼容适配器（第 02 章），换 DeepSeek/其他兼容端点只改环境变量。
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Any

from apexpilot.agentkit.model import (
    BaseModelProvider,
    ModelCapabilities,
    ModelChunk,
    Usage,
)
from apexpilot.providers import OpenAICompatibleProvider

PLANNER_PROMPT = """你是运维分诊。把用户的故障描述拆成若干可独立执行的排查维度。

只输出 JSON 数组，元素是简短的中文排查任务。可选维度：查日志、查指标、查变更。
例如：["查日志", "查指标"]

不要解释，不要加任何前后缀。"""

SUMMARIZER_PROMPT = """你是运维主管。根据各维度的排查结论，给出最终判断。

要求：
- 先说是否需要处置（需要 / 不需要）
- 如果日志与指标都指向资源耗尽，且近期有变更，优先怀疑变更是诱因
- 三句话以内，不要罗列过程"""


class ScriptedModel(BaseModelProvider):
    """固定返回一段文本，用于没有凭证时跑通流程。"""

    def __init__(self, text: str, *, name: str = "scripted") -> None:
        self._text = text
        self._name = name
        self.calls = 0

    @property
    def model_id(self) -> str:
        return f"mock:{self._name}"

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities()

    async def _astream(
        self, messages: Sequence[Any], *, tools: Sequence[Any] = (), **options: Any
    ) -> AsyncIterator[ModelChunk]:
        self.calls += 1
        yield ModelChunk(
            delta_text=self._text,
            finish_reason="stop",
            usage=Usage(input_tokens=120, output_tokens=40),
        )


@dataclass(frozen=True)
class ModelSet:
    planner: BaseModelProvider
    summarizer: BaseModelProvider
    mock: bool
    label: str


def build_models() -> ModelSet:
    """按环境变量决定用真模型还是脚本模型。

    支持的环境变量：
    - ``OPENAI_API_KEY``：没有就退回脚本模型
    - ``OPS_BASE_URL`` / ``OPS_MODEL`` / ``OPS_VENDOR``：换端点（如 DeepSeek）
    """
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        return ModelSet(
            planner=ScriptedModel('["查日志", "查指标", "查变更"]', name="planner"),
            summarizer=ScriptedModel(
                "需要处置：日志显示连接池打满、指标显示连接 40/40，"
                "且最近有 api v1.4.2 发布，建议先回滚该版本并上调连接池上限。",
                name="summarizer",
            ),
            mock=True,
            label="mock:scripted（未配置 OPENAI_API_KEY）",
        )

    provider = OpenAICompatibleProvider(
        api_key=api_key,
        model=os.environ.get("OPS_MODEL", "gpt-4o-mini"),
        base_url=os.environ.get("OPS_BASE_URL", "https://api.openai.com/v1"),
        vendor=os.environ.get("OPS_VENDOR", "openai-compat"),
    )
    return ModelSet(planner=provider, summarizer=provider, mock=False, label=provider.model_id)
