"""多模型回退。

回退本身是骨架，判定哪些错误该换模型是供应商知识、由宿主注入。
最要紧的两条约束：不传谓词就不回退；流已经开始输出就不能再换。
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Sequence

import pytest

from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import BaseModelProvider, ModelCapabilities, ModelChunk
from apexpilot.providers.fallback import AllModelsFailedError, FallbackProvider


class FakeProvider(BaseModelProvider):
    """按脚本产出 chunk，或在第 n 个 chunk 上抛错。"""

    def __init__(
        self,
        model_id: str,
        *,
        texts: Sequence[str] = ("ok",),
        fail_before: Exception | None = None,
        fail_after: Exception | None = None,
        fail_at: int = 1,
    ) -> None:
        self._model_id = model_id
        self._texts = tuple(texts)
        self._fail_before = fail_before
        self._fail_after = fail_after
        self._fail_at = fail_at
        self.calls = 0

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities(supports_tools=True)

    async def _astream(
        self, messages: Sequence[Message], *, tools: Sequence[Any] = (), **options: Any
    ) -> AsyncIterator[ModelChunk]:
        self.calls += 1
        if self._fail_before is not None:
            raise self._fail_before
        for i, text in enumerate(self._texts):
            if self._fail_after is not None and i == self._fail_at:
                raise self._fail_after
            yield ModelChunk(delta_text=text)


HELLO = [Message.user("hi")]


async def _collect(provider: BaseModelProvider) -> str:
    return "".join([c.delta_text async for c in provider.astream(HELLO) if c.delta_text])


class TestFallback:
    @pytest.mark.asyncio
    async def test_first_succeeds_second_untouched(self):
        a = FakeProvider("a", texts=("来自A",))
        b = FakeProvider("b", texts=("来自B",))
        fp = FallbackProvider([a, b], should_fallback=lambda e: True)
        assert await _collect(fp) == "来自A"
        assert b.calls == 0

    @pytest.mark.asyncio
    async def test_falls_back_when_predicate_allows(self):
        a = FakeProvider("a", fail_before=RuntimeError("限流"))
        b = FakeProvider("b", texts=("来自B",))
        fp = FallbackProvider([a, b], should_fallback=lambda e: "限流" in str(e))
        assert await _collect(fp) == "来自B"
        assert a.calls == 1 and b.calls == 1

    @pytest.mark.asyncio
    async def test_does_not_fall_back_when_predicate_rejects(self):
        """上下文超限换同尺寸模型没用——谓词说不行就原样抛。"""
        a = FakeProvider("a", fail_before=ValueError("context length exceeded"))
        b = FakeProvider("b", texts=("来自B",))
        fp = FallbackProvider([a, b], should_fallback=lambda e: "限流" in str(e))
        with pytest.raises(ValueError, match="context length"):
            await _collect(fp)
        assert b.calls == 0

    @pytest.mark.asyncio
    async def test_no_predicate_means_no_fallback(self):
        """不传谓词 = 不回退，行为与直接用主模型完全一致。"""
        a = FakeProvider("a", fail_before=RuntimeError("挂了"))
        b = FakeProvider("b")
        fp = FallbackProvider([a, b])
        with pytest.raises(RuntimeError, match="挂了"):
            await _collect(fp)
        assert b.calls == 0


class TestNoMidstreamSwitch:
    @pytest.mark.asyncio
    async def test_does_not_switch_after_first_chunk(self):
        """已经吐了内容就不能换模型：前半段 A、后半段 B 拼起来是两段话。"""
        a = FakeProvider("a", texts=("前半", "后半"), fail_after=RuntimeError("断流"), fail_at=1)
        b = FakeProvider("b", texts=("来自B",))
        fp = FallbackProvider([a, b], should_fallback=lambda e: True)

        got: list[str] = []
        with pytest.raises(RuntimeError, match="断流"):
            async for chunk in fp.astream(HELLO):
                if chunk.delta_text:
                    got.append(chunk.delta_text)

        assert got == ["前半"]
        assert b.calls == 0


class TestAllFailed:
    @pytest.mark.asyncio
    async def test_raises_with_attempts(self):
        a = FakeProvider("a", fail_before=RuntimeError("限流"))
        b = FakeProvider("b", fail_before=RuntimeError("超时"))
        fp = FallbackProvider([a, b], should_fallback=lambda e: True)
        with pytest.raises(AllModelsFailedError) as ei:
            await _collect(fp)
        assert [m for m, _ in ei.value.attempts] == ["a", "b"]
        assert "2 个候选模型全部失败" in str(ei.value)


class TestOnFallback:
    @pytest.mark.asyncio
    async def test_callback_reports_index_and_model(self):
        a = FakeProvider("a", fail_before=RuntimeError("限流"))
        b = FakeProvider("b")
        seen: list[tuple[int, str]] = []
        fp = FallbackProvider(
            [a, b],
            should_fallback=lambda e: True,
            on_fallback=lambda i, m, e: seen.append((i, m)),
        )
        await _collect(fp)
        assert seen == [(0, "a")]


class TestIdentity:
    def test_model_id_is_primary(self):
        fp = FallbackProvider([FakeProvider("primary"), FakeProvider("backup")])
        assert fp.model_id == "primary"

    def test_capabilities_are_primarys_not_union(self):
        """取并集会让上层以为支持视觉，实际主模型不支持。"""
        fp = FallbackProvider([FakeProvider("a"), FakeProvider("b")])
        assert fp.capabilities.supports_tools is True

    def test_rejects_empty_candidates(self):
        with pytest.raises(ValueError, match="至少需要一个候选模型"):
            FallbackProvider([])
