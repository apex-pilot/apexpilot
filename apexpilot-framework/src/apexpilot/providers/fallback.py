"""多模型回退：一个 provider 挂了换下一个。

## 为什么放在 SDK

「主模型限流了换备用模型」几乎每个上线的产品都要做，但**哪些错误该回退**是
**供应商知识**不是框架知识：限流（429）通常该回退、上下文超限（400 context
length）回退到同尺寸模型没用、配额耗尽该告警而不是静默换、认证失败换谁都一样。

所以这里只提供**回退的骨架**，判定逻辑由宿主注入一个谓词。不传谓词就不回退
——不是"默认开启再让你关掉"，而是构造时就决定它是不是回退器。

## 一条硬限制：已经开始输出就不能换

流式输出一旦有 chunk 发出去，就不能再换模型了——前半段来自 A、后半段来自 B，
拼起来是两段不同的话，还可能出现前后矛盾的结论。所以只在**首个 chunk 之前**
允许回退，之后失败直接上抛。

非流式的 ``ainvoke``（由基类聚合 ``_astream`` 得到）天然满足这个约束。
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Callable, Optional, Sequence

from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import BaseModelProvider, ModelCapabilities, ModelChunk

__all__ = ("AllModelsFailedError", "FallbackProvider")


class AllModelsFailedError(RuntimeError):
    """所有候选模型都失败了。

    ``attempts`` 记录每个候选的失败原因，便于回答「为什么切了三次还是不行」。
    """

    def __init__(self, attempts: Sequence[tuple[str, Exception]]) -> None:
        self.attempts = tuple(attempts)
        detail = "；".join(f"{model}: {type(exc).__name__}: {exc}" for model, exc in attempts)
        super().__init__(f"{len(self.attempts)} 个候选模型全部失败 —— {detail}")


#: 判断某个异常是否值得换下一个模型。
ShouldFallback = Callable[[Exception], bool]

#: 换模型时的回调：``(第几个候选的索引, 刚失败的模型, 异常)``。
OnFallback = Callable[[int, str, Exception], None]


def _never_fallback(_exc: Exception) -> bool:
    """默认判定：从不回退。

    SDK 不知道对面是哪家供应商、哪些错误可重试，猜错比不猜更糟——
    比如把「上下文超限」当可回退，会连着三个模型全失败，最后报一个
    跟真实原因无关的「全部失败」。
    """
    return False


class FallbackProvider(BaseModelProvider):
    """按顺序尝试多个 provider，前一个失败换下一个。

    参数:
        candidates: 候选 provider，第一个是主模型。顺序即优先级。
        should_fallback: 判断异常是否值得换模型。**不传就永不回退**——
            这样构造出来的实例行为与直接用第一个 provider 完全一致。
        on_fallback: 换模型时的回调，宿主用它发事件、记日志、累加指标。

    用法::

        provider = FallbackProvider(
            [primary, backup],
            should_fallback=lambda e: isinstance(e, ModelRateLimitedError),
            on_fallback=lambda i, model, e: logger.warning("模型 %s 失败，切下一个: %s", model, e),
        )
    """

    def __init__(
        self,
        candidates: Sequence[BaseModelProvider],
        *,
        should_fallback: Optional[ShouldFallback] = None,
        on_fallback: Optional[OnFallback] = None,
    ) -> None:
        if not candidates:
            raise ValueError("FallbackProvider 至少需要一个候选模型")
        self._candidates = tuple(candidates)
        # 构造期定型：不传谓词就是「永不回退」，运行时不做任何分支判断
        self._should_fallback: ShouldFallback = should_fallback or _never_fallback
        self._on_fallback = on_fallback

    # ------------------------------------------------------------------ 属性
    @property
    def model_id(self) -> str:
        """报主模型的标识——计量和日志里看到的应该是「本来想用哪个」。"""
        return self._candidates[0].model_id

    @property
    def capabilities(self) -> ModelCapabilities:
        """取主模型的能力声明。

        不取并集：多个候选中只有主模型会真正被调用（除非它失败），
        用并集会让上层以为「支持视觉」，实际主模型不支持。
        """
        return self._candidates[0].capabilities

    @property
    def candidates(self) -> tuple[BaseModelProvider, ...]:
        return self._candidates

    # ------------------------------------------------------------------ 流式
    async def _astream(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[Any] = (),
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        attempts: list[tuple[str, Exception]] = []

        for index, provider in enumerate(self._candidates):
            emitted = False
            try:
                async for chunk in provider.astream(messages, tools=tools, **options):
                    emitted = True
                    yield chunk
                return
            except Exception as exc:  # noqa: BLE001 - 是否回退由谓词决定，不是异常类型
                # 已经产出过内容就不能换：前半段 A、后半段 B 拼起来是两段话
                if emitted or not self._should_fallback(exc):
                    raise
                attempts.append((provider.model_id, exc))
                if self._on_fallback is not None:
                    self._on_fallback(index, provider.model_id, exc)

        raise AllModelsFailedError(attempts)
