"""流式超时保护。

两种超时分开：空闲（卡住）与总数（慢）。只配一种都有漏网的场景。
"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, Sequence

import pytest

from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import (
    BaseModelProvider,
    ModelCapabilities,
    ModelChunk,
    ModelTimeoutError,
)
from apexpilot.providers.timeout import IdleTimeoutProvider


class SlowProvider(BaseModelProvider):
    """每个 chunk 前停 ``delay`` 秒。"""

    def __init__(
        self,
        model_id: str = "slow",
        texts: Sequence[str] = ("a", "b"),
        delay: float = 0.01,
    ) -> None:
        self._model_id = model_id
        self._texts = tuple(texts)
        self._delay = delay
        self.closed = False

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities(supports_tools=True)

    async def _astream(
        self, messages: Sequence[Message], *, tools: Sequence[Any] = (), **options: Any
    ) -> AsyncIterator[ModelChunk]:
        try:
            for text in self._texts:
                await asyncio.sleep(self._delay)
                yield ModelChunk(delta_text=text)
        finally:
            self.closed = True


HELLO = [Message.user("hi")]


async def _collect(provider: BaseModelProvider) -> str:
    return "".join([c.delta_text async for c in provider.astream(HELLO) if c.delta_text])


class TestNormal:
    @pytest.mark.asyncio
    async def test_fast_stream_passes_through(self):
        p = IdleTimeoutProvider(SlowProvider(delay=0.001), idle_timeout=1.0)
        assert await _collect(p) == "ab"

    def test_identity_proxied(self):
        p = IdleTimeoutProvider(SlowProvider("m1"), idle_timeout=5.0)
        assert p.model_id == "m1"
        assert p.capabilities.supports_tools is True


class TestIdle:
    @pytest.mark.asyncio
    async def test_idle_timeout_raises(self):
        """模型卡住不吐字，不是慢——该掐。"""
        p = IdleTimeoutProvider(SlowProvider(texts=("x",), delay=0.5), idle_timeout=0.05)
        with pytest.raises(ModelTimeoutError, match="没有新数据"):
            await _collect(p)

    @pytest.mark.asyncio
    async def test_stream_closed_on_timeout(self):
        """掐断时要关底层流，否则 HTTP 连接挂着不放。"""
        inner = SlowProvider(texts=("x",), delay=0.5)
        p = IdleTimeoutProvider(inner, idle_timeout=0.05)
        with pytest.raises(ModelTimeoutError):
            await _collect(p)
        await asyncio.sleep(0.01)
        assert inner.closed is True


class TestTotal:
    @pytest.mark.asyncio
    async def test_total_timeout_raises(self):
        """一直有输出但太慢——空闲超时不触发，总超时要拦住。"""
        # 每 0.08s 吐一个 chunk：idle(0.15) 永远不会触发，只有总时长能拦住
        p = IdleTimeoutProvider(
            SlowProvider(texts=("a", "b", "c", "d"), delay=0.08),
            idle_timeout=0.15,
            total_timeout=0.25,
        )
        with pytest.raises(ModelTimeoutError, match="总时长"):
            await _collect(p)

    @pytest.mark.asyncio
    async def test_total_allows_normal_long_answer(self):
        """总超时给得够，长回答不能被砍。"""
        p = IdleTimeoutProvider(
            SlowProvider(texts=("a", "b"), delay=0.01),
            idle_timeout=1.0,
            total_timeout=5.0,
        )
        assert await _collect(p) == "ab"


class TestValidation:
    def test_rejects_non_positive_idle(self):
        with pytest.raises(ValueError, match="idle_timeout 必须为正数"):
            IdleTimeoutProvider(SlowProvider(), idle_timeout=0)

    def test_rejects_total_smaller_than_idle(self):
        """总数小于空闲时，idle 配置形同虚设，构造期就拒绝。"""
        with pytest.raises(ValueError, match="小于 idle_timeout"):
            IdleTimeoutProvider(SlowProvider(), idle_timeout=10.0, total_timeout=5.0)


class TestComposition:
    """超时与回退怎么叠——顺序不同，语义完全不同。"""

    @pytest.mark.asyncio
    async def test_timeout_inside_fallback_switches_model(self):
        """Timeout(每个候选) 套在 Fallback 里：A 卡住→掐断→换 B。

        这是想要的：一个模型挂了不该拖死整个请求。
        """
        from apexpilot.providers.fallback import FallbackProvider

        slow = SlowProvider("carded", texts=("x",), delay=0.5)
        fast = SlowProvider("fast", texts=("来自B",), delay=0.001)
        fp = FallbackProvider(
            [
                IdleTimeoutProvider(slow, idle_timeout=0.05),
                IdleTimeoutProvider(fast, idle_timeout=1.0),
            ],
            should_fallback=lambda e: isinstance(e, ModelTimeoutError),
        )
        assert await _collect(fp) == "来自B"

    @pytest.mark.asyncio
    async def test_fallback_inside_timeout_kills_whole_thing(self):
        """Fallback 套在 Timeout 里：整体有总时限，回退再多也超不出这个预算。"""
        from apexpilot.providers.fallback import FallbackProvider

        a = SlowProvider("a", texts=("a",), delay=0.2)
        b = SlowProvider("b", texts=("b",), delay=0.2)
        fp = IdleTimeoutProvider(
            FallbackProvider([a, b], should_fallback=lambda e: True),
            idle_timeout=0.05,
        )
        with pytest.raises(ModelTimeoutError):
            await _collect(fp)
