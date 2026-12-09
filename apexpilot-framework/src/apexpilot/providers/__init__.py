"""内置的**协议级**模型适配器与通用组合器（零第三方依赖）。

这里放两类东西：

**协议适配**——一份实现覆盖一个协议族，供应商本身仍由宿主的端点 / 模型 / 凭证
决定，所以内置它们不违背 ``agentkit/agent-run`` 的 notDoing（「不内置任何具体供应商」）：

- :class:`OpenAICompatibleProvider`：``POST /chat/completions`` 那套（DeepSeek / 通义 /
  月之暗面 / vLLM / Ollama / one-api …）
- :class:`AnthropicProvider`：Anthropic Messages（``/v1/messages``）

**组合器**——把多个 provider 按规则组织起来，自身不碰网络：

- :class:`FallbackProvider`：前一个失败换下一个，哪些错误可回退由宿主注入
- :class:`IdleTimeoutProvider`：给流加空闲超时与总超时

某家的私有行为（非标准分片、私有参数、多模态块形状）仍需宿主自己实现
``BaseModelProvider``，参考 ``sdk/examples/providers/``。
"""

from .anthropic import AnthropicProvider
from .fallback import AllModelsFailedError, FallbackProvider
from .openai_compat import OpenAICompatibleProvider
from .timeout import IdleTimeoutProvider

__all__ = (
    "AllModelsFailedError",
    "AnthropicProvider",
    "FallbackProvider",
    "IdleTimeoutProvider",
    "OpenAICompatibleProvider",
)
