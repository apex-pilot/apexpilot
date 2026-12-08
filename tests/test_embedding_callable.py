"""CallableEmbedding：把宿主函数接入为 EmbeddingProvider。"""

from __future__ import annotations

import pytest

from apexpilot.adapters.embedding import CallableEmbedding, EmbeddingError


def _sync_func(texts):
    return [[float(len(t)), 1.0, 0.5] for t in texts]


async def _async_func(texts):
    return [[float(len(t)), 1.0, 0.5] for t in texts]


class TestCallableEmbedding:
    @pytest.mark.asyncio
    async def test_sync_function(self):
        emb = CallableEmbedding(_sync_func, dim=3, model_id="test-v1")
        vectors = await emb.aembed(["a", "bb"])
        assert vectors == ((1.0, 1.0, 0.5), (2.0, 1.0, 0.5))
        assert emb.dim == 3
        assert emb.model_id == "test-v1"

    @pytest.mark.asyncio
    async def test_async_function(self):
        emb = CallableEmbedding(_async_func, dim=3, model_id="test-v1")
        vectors = await emb.aembed(["abc"])
        assert vectors == ((3.0, 1.0, 0.5),)

    @pytest.mark.asyncio
    async def test_empty_input(self):
        emb = CallableEmbedding(_sync_func, dim=3, model_id="test-v1")
        assert await emb.aembed([]) == ()

    @pytest.mark.asyncio
    async def test_report_mismatch(self):
        def short(texts):
            return [[0.0, 0.0, 0.0] for _ in texts[:-1]]

        emb = CallableEmbedding(short, dim=3, model_id="test-v1")
        with pytest.raises(EmbeddingError, match="条数与输入不一致"):
            await emb.aembed(["a", "b"])

    @pytest.mark.asyncio
    async def test_dim_mismatch(self):
        def bad(texts):
            return [[0.0, 0.0] for _ in texts]

        emb = CallableEmbedding(bad, dim=3, model_id="test-v1")
        with pytest.raises(EmbeddingError, match="与声明的 dim=3 不符"):
            await emb.aembed(["a"])

    @pytest.mark.asyncio
    async def test_empty_vector(self):
        def bad(texts):
            return [[] for _ in texts]

        emb = CallableEmbedding(bad, dim=3, model_id="test-v1")
        with pytest.raises(EmbeddingError, match="向量为空"):
            await emb.aembed(["a"])

    @pytest.mark.asyncio
    async def test_return_none(self):
        def bad(texts):
            return None

        emb = CallableEmbedding(bad, dim=3, model_id="test-v1")
        with pytest.raises(EmbeddingError, match="返回了 None"):
            await emb.aembed(["a"])

    @pytest.mark.asyncio
    async def test_return_not_iterable(self):
        def bad(texts):
            return 42

        emb = CallableEmbedding(bad, dim=3, model_id="test-v1")
        with pytest.raises(EmbeddingError, match="必须返回可迭代的向量序列"):
            await emb.aembed(["a"])

    @pytest.mark.asyncio
    async def test_function_error_wrapped(self):
        def boom(texts):
            raise RuntimeError("服务挂了")

        emb = CallableEmbedding(boom, dim=3, model_id="test-v1")
        with pytest.raises(EmbeddingError, match="服务挂了"):
            await emb.aembed(["a"])

    @pytest.mark.asyncio
    async def test_non_numeric_vector(self):
        def bad(texts):
            return [["x"] for _ in texts]

        emb = CallableEmbedding(bad, dim=1, model_id="test-v1")
        with pytest.raises(EmbeddingError, match="无法转成数值序列"):
            await emb.aembed(["a"])

    def test_invalid_dim(self):
        with pytest.raises(EmbeddingError, match="dim 必须为正数"):
            CallableEmbedding(_sync_func, dim=0, model_id="test-v1")

    def test_empty_model_id(self):
        with pytest.raises(EmbeddingError, match="model_id 不能为空"):
            CallableEmbedding(_sync_func, dim=3, model_id="   ")

    def test_not_callable(self):
        with pytest.raises(EmbeddingError, match="需要可调用的 func"):
            CallableEmbedding("not-a-func", dim=3, model_id="test-v1")  # type: ignore[arg-type]
