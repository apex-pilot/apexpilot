"""流式调用的空闲超时与总超时。

## 两种超时要分开

**空闲超时**：多久没有新 chunk 就掐断。模型正常生成长文本时可能几十秒才吐完，
但不会几十秒一个字符都不吐——卡住和慢是两回事，只有卡住该掐。

**总超时**：这次调用最多允许花多久。防止一个"每分钟吐一个字符"的模型把
整个请求挂在那里：空闲超时永远不会触发，但用户已经等了一小时。

两个都配才算完整保护：只配空闲，慢模型能耗死请求；只配总数，正常的长回答
会在中途被砍掉。

## 为什么是组合器

和 ``FallbackProvider`` 一样，它不碰网络、不认识任何供应商，只是把内层 provider
的流包一层计时。宿主可以自由决定套不套、套几层。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, AsyncIterator, Optional, Sequence

from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import (
    BaseModelProvider,
    ModelCapabilities,
    ModelChunk,
    ModelTimeoutError,
)

__all__ = ("IdleTimeoutProvider",)


class IdleTimeoutProvider(BaseModelProvider):
    """给内层 provider 的流加超时保护。

    参数:
        inner: 被保护的 provider。
        idle_timeout: 连续多少秒没有新 chunk 就判定卡住。必须为正。
        total_timeout: 整个调用最多允许多久，``None`` 表示不限制。

    超时抛 :class:`ModelTimeoutError`。它比 ``asyncio.TimeoutError`` 多带了
    「是空闲卡住还是总时长用尽」的信息，调用方据此决定是重试、换模型还是报错。
    """

    def __init__(
        self,
        inner: BaseModelProvider,
        *,
        idle_timeout: float = 60.0,
        total_timeout: Optional[float] = None,
    ) -> None:
        if idle_timeout <= 0:
            raise ValueError(f"idle_timeout 必须为正数，收到 {idle_timeout!r}")
        if total_timeout is not None and total_timeout <= 0:
            raise ValueError(f"total_timeout 必须为正数或 None，收到 {total_timeout!r}")
        if total_timeout is not None and total_timeout < idle_timeout:
            raise ValueError(
                f"total_timeout({total_timeout}) 小于 idle_timeout({idle_timeout})："
                "总时长会在第一次空闲判定前就用尽，idle 配置形同虚设"
            )
        self._inner = inner
        self._idle_timeout = idle_timeout
        self._total_timeout = total_timeout

    # ------------------------------------------------------------------ 属性
    @property
    def model_id(self) -> str:
        return self._inner.model_id

    @property
    def capabilities(self) -> ModelCapabilities:
        return self._inner.capabilities

    @property
    def idle_timeout(self) -> float:
        return self._idle_timeout

    @property
    def total_timeout(self) -> Optional[float]:
        return self._total_timeout

    # ------------------------------------------------------------------ 流式
    async def _astream(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[Any] = (),
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        stream = self._inner.astream(messages, tools=tools, **options)
        aiter = stream.__aiter__()
        start = time.monotonic()

        try:
            while True:
                wait = self._idle_timeout
                if self._total_timeout is not None:
                    remaining = self._total_timeout - (time.monotonic() - start)
                    if remaining <= 0:
                        raise ModelTimeoutError(
                            f"总时长 {self._total_timeout:.0f}s 用尽（模型 {self.model_id}）"
                        )
                    wait = min(wait, remaining)

                try:
                    chunk = await asyncio.wait_for(aiter.__anext__(), timeout=wait)
                except StopAsyncIteration:
                    return
                except asyncio.TimeoutError:
                    # 区分两种超时：到这一步说明是 wait 到点，可能是 idle 也可能是总数
                    elapsed = time.monotonic() - start
                    if (
                        self._total_timeout is not None
                        and elapsed >= self._total_timeout - 1e-6
                    ):
                        raise ModelTimeoutError(
                            f"总时长 {self._total_timeout:.0f}s 用尽（模型 {self.model_id}）"
                        ) from None
                    raise ModelTimeoutError(
                        f"连续 {self._idle_timeout:.0f}s 没有新数据（模型 {self.model_id}）"
                    ) from None

                yield chunk
        finally:
            # 提前退出（超时/调用方 break）时关掉底层流，让 HTTP 连接能释放
            close = getattr(aiter, "aclose", None)
            if close is not None:
                try:
                    await close()
                except Exception:  # noqa: BLE001 - 关闭失败不该盖住真正的错误
                    pass
