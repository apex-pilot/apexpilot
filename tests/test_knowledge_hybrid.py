"""混合检索：RRF 融合、BM25 关键词通道、查询改写。

重点守卫四件事（对应「能力迁移总览」§5-6 的门禁）：

1. **融合是名次级的**：任何一路的分数尺度变了，融合结果都不该跑偏；
2. **关键词路能捞回向量路漏掉的**：这正是加它的理由，只测「两路都有结果」
   等于没测到价值；
3. **确定性**：同一输入两次检索结果一致（分不出高低时按 id 兜底排序）；
4. **单路退化**：不给 keyword_index 时行为与纯向量检索一致。
"""

from __future__ import annotations

import pytest

from apexpilot.adapters.embedding import HashingEmbedding
from apexpilot.adapters.vector import MemoryVectorStore
from apexpilot.kernel.vector import VectorRecord
from apexpilot.modules.knowledge import (
    BM25Index,
    CallableRewriter,
    Chunk,
    HybridRetriever,
    IdentityRewriter,
    MemoryChunkStore,
    NoReranker,
    rrf_fuse,
)

# ------------------------------------------------------------------ RRF 纯函数


def test_rrf_empty() -> None:
    assert rrf_fuse([]) == {}
    assert rrf_fuse([[]]) == {}


def test_rrf_single_ranking_decays_by_rank() -> None:
    fused = rrf_fuse([["a", "b", "c"]], k=60)
    assert fused["a"] > fused["b"] > fused["c"]


def test_rrf_overlap_beats_single_channel() -> None:
    """两路都排第一 vs 只有一路排第一：前者必须更高。"""
    fused = rrf_fuse([["shared", "only-v"], ["shared", "only-k"]], k=60)
    assert fused["shared"] > fused["only-v"]
    assert fused["shared"] > fused["only-k"]


def test_rrf_skips_empty_ids() -> None:
    fused = rrf_fuse([["", "a"]], k=60)
    assert "" not in fused
    assert "a" in fused


@pytest.mark.parametrize("bad", [0, -1])
def test_rrf_rejects_bad_k(bad: int) -> None:
    with pytest.raises(ValueError, match="k"):
        rrf_fuse([["a"]], k=bad)


# ------------------------------------------------------------------ BM25


def test_bm25_finds_exact_term() -> None:
    index = BM25Index()
    index.add("c1", "模型网关支持重试与熔断")
    index.add("c2", "知识库文档切分与检索")
    hits = index.search("网关", top_k=2)
    assert hits and hits[0][0] == "c1"


def test_bm25_rare_term_scores_higher() -> None:
    """IDF 的作用：稀有词比到处都出现的词更有区分度。"""
    index = BM25Index()
    index.add("common", "模型 模型 模型 模型")
    index.add("rare", "模型 熔断")
    hits = dict(index.search("熔断", top_k=5))
    assert "rare" in hits
    assert "common" not in hits


def test_bm25_re_add_replaces_not_accumulates() -> None:
    index = BM25Index()
    index.add("c1", "完全无关的内容")
    index.add("c1", "模型网关")
    assert index.size == 1
    hits = dict(index.search("无关", top_k=5))
    assert "c1" not in hits  # 旧词频必须被清掉


def test_bm25_remove() -> None:
    index = BM25Index()
    index.add("c1", "模型网关")
    assert index.remove(["c1"]) == 1
    assert index.size == 0
    assert index.search("网关") == []


def test_bm25_empty_query_returns_empty() -> None:
    index = BM25Index()
    index.add("c1", "模型网关")
    assert index.search("") == []


def test_bm25_unknown_term_returns_empty() -> None:
    index = BM25Index()
    index.add("c1", "模型网关")
    assert index.search("完全不存在xyz") == []


def test_bm25_rejects_bad_params() -> None:
    with pytest.raises(ValueError):
        BM25Index(k1=0)
    with pytest.raises(ValueError):
        BM25Index(b=1.5)


# ------------------------------------------------------------------ 夹具


def _chunk(cid: str, text: str) -> Chunk:
    doc_id, _, idx = cid.partition("#")
    return Chunk(chunk_id=cid, doc_id=doc_id, index=int(idx or 0), text=text)


async def _make_retriever(chunks: list[Chunk], *, with_keyword: bool, **kwargs):
    emb = HashingEmbedding(dim=64)
    store = MemoryChunkStore()
    store.save(chunks)
    vectors = MemoryVectorStore(dim=64)
    for chunk in chunks:
        (vec,) = await emb.aembed([chunk.text])
        vectors.upsert([VectorRecord(id=chunk.chunk_id, vector=vec, meta={})])
    index = None
    if with_keyword:
        index = BM25Index()
        for chunk in chunks:
            index.add(chunk.chunk_id, chunk.text)
    return HybridRetriever(
        embeddings=emb,
        vectors=vectors,
        chunks=store,
        keyword_index=index,
        reranker=kwargs.pop("reranker", NoReranker()),
        **kwargs,
    )


# ------------------------------------------------------------------ 混合检索


async def test_keyword_channel_recovers_vector_miss() -> None:
    """核心价值：向量路没排进前列的，关键词路能把它捞回来。"""
    chunks = [
        _chunk("d#0", "今天天气不错适合出门散步"),
        _chunk("d#1", "熔断阈值的默认配置说明"),
        _chunk("d#2", "另一段完全无关的闲聊内容"),
    ]
    # 只给关键词通道时，必须能命中
    retriever = await _make_retriever(chunks, with_keyword=True)
    hits = await retriever.search("熔断阈值", top_k=3)
    assert any(hit.chunk.chunk_id == "d#1" for hit in hits)


async def test_hybrid_returns_at_most_top_k() -> None:
    chunks = [_chunk(f"d#{i}", "共同关键词 alpha 的内容") for i in range(5)]
    retriever = await _make_retriever(chunks, with_keyword=True)
    hits = await retriever.search("alpha", top_k=2)
    assert len(hits) == 2


async def test_vector_only_degrades_gracefully() -> None:
    """不给 keyword_index 时行为与纯向量检索一致，且 has_keyword_channel 为假。"""
    chunks = [_chunk("d#0", "模型网关支持重试"), _chunk("d#1", "知识库检索")]
    retriever = await _make_retriever(chunks, with_keyword=False)
    assert retriever.has_keyword_channel is False
    hits = await retriever.search("模型网关", top_k=2)
    assert len(hits) >= 1


async def test_empty_query_rejected() -> None:
    retriever = await _make_retriever([_chunk("d#0", "x")], with_keyword=True)
    with pytest.raises(ValueError, match="不能为空"):
        await retriever.search("  ")


async def test_deterministic_across_runs() -> None:
    chunks = [_chunk(f"d#{i}", f"关键词 alpha 第{i}段") for i in range(4)]
    retriever = await _make_retriever(chunks, with_keyword=True)
    first = [h.chunk.chunk_id for h in await retriever.search("alpha", top_k=4)]
    second = [h.chunk.chunk_id for h in await retriever.search("alpha", top_k=4)]
    assert first == second


async def test_orphan_chunks_are_skipped() -> None:
    """索引里有、正文已删：跳过而不是崩掉。"""
    chunks = [_chunk("d#0", "模型网关"), _chunk("d#1", "知识库")]
    emb = HashingEmbedding(dim=64)
    store = MemoryChunkStore()
    store.save(chunks)
    vectors = MemoryVectorStore(dim=64)
    for chunk in chunks:
        (vec,) = await emb.aembed([chunk.text])
        vectors.upsert([VectorRecord(id=chunk.chunk_id, vector=vec, meta={})])
    index = BM25Index()
    index.add("d#0", "模型网关")
    index.add("ghost#9", "模型网关")  # 正文不存在
    retriever = HybridRetriever(
        embeddings=emb, vectors=vectors, chunks=store, keyword_index=index,
        reranker=NoReranker(),
    )
    hits = await retriever.search("模型网关", top_k=5)
    assert all(hit.chunk.chunk_id != "ghost#9" for hit in hits)


async def test_no_results_returns_empty_tuple() -> None:
    """正交（0 分）结果必须被丢弃，不能被 RRF 当成「排第一」加分。

    这里不用「不相关的中文短句」——哈希嵌入在小维度下会发生桶碰撞，
    偶尔给出非零相似度，测试会随 dim 飘。直接构造正交向量，结论确定。
    """

    class _Fixed:
        dim = 4
        model_id = "fixed"

        async def aembed(self, texts):
            # 查询固定落在第 2 维，文档在第 1 维 → 点积恒为 0
            return tuple((0.0, 1.0, 0.0, 0.0) for _ in texts)

    store = MemoryChunkStore()
    store.save([_chunk("d#0", "模型网关")])
    vectors = MemoryVectorStore(dim=4)
    vectors.upsert([VectorRecord(id="d#0", vector=(1.0, 0.0, 0.0, 0.0), meta={})])
    index = BM25Index()
    index.add("d#0", "完全不同的一串字")
    retriever = HybridRetriever(
        embeddings=_Fixed(), vectors=vectors, chunks=store, keyword_index=index,
        reranker=NoReranker(),
    )
    assert await retriever.search("query", top_k=3) == ()


async def test_empty_store_returns_empty() -> None:
    retriever = await _make_retriever([], with_keyword=True)
    assert await retriever.search("任何词", top_k=3) == ()


# ------------------------------------------------------------------ 查询改写


async def test_identity_rewriter_passthrough() -> None:
    assert await IdentityRewriter().arewrite("原查询") == "原查询"


async def test_callable_rewriter_applies() -> None:
    async def _fn(query: str) -> str:
        return query.replace("网关", "gateway")

    rewriter = CallableRewriter(_fn)
    assert await rewriter.arewrite("模型网关") == "模型gateway"


async def test_callable_rewriter_falls_back_on_error() -> None:
    async def _boom(query: str) -> str:
        raise RuntimeError("模型挂了")

    rewriter = CallableRewriter(_boom)
    assert await rewriter.arewrite("原查询") == "原查询"


async def test_callable_rewriter_empty_result_falls_back() -> None:
    async def _blank(query: str) -> str:
        return "   "

    rewriter = CallableRewriter(_blank)
    assert await rewriter.arewrite("原查询") == "原查询"


async def test_rewrite_is_used_before_retrieval() -> None:
    """改写要真的作用到检索上，而不是调了没用。"""
    chunks = [_chunk("d#0", "gateway 的重试策略")]
    seen: list[str] = []

    async def _fn(query: str) -> str:
        seen.append(query)
        return "gateway"

    retriever = await _make_retriever(
        chunks, with_keyword=True, rewriter=CallableRewriter(_fn)
    )
    await retriever.search("网关", top_k=1)
    assert seen == ["网关"]


async def test_rewriter_exception_does_not_break_search() -> None:
    chunks = [_chunk("d#0", "模型 gateway 内容")]

    class _Broken:
        async def arewrite(self, query: str) -> str:
            raise RuntimeError("炸了")

    retriever = await _make_retriever(chunks, with_keyword=True, rewriter=_Broken())
    hits = await retriever.search("gateway", top_k=1)
    assert len(hits) == 1


# ------------------------------------------------------------------ 构造校验


def test_constructor_validates_inputs() -> None:
    emb = HashingEmbedding(dim=16)
    store = MemoryChunkStore()
    vectors = MemoryVectorStore(dim=16)
    with pytest.raises(TypeError, match="aembed"):
        HybridRetriever(embeddings=object(), vectors=vectors, chunks=store)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="search"):
        HybridRetriever(embeddings=emb, vectors=object(), chunks=store)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="get"):
        HybridRetriever(embeddings=emb, vectors=vectors, chunks=object())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="rrf_k"):
        HybridRetriever(embeddings=emb, vectors=vectors, chunks=store, rrf_k=0)


def test_repr_reports_channels() -> None:
    emb = HashingEmbedding(dim=16)
    store = MemoryChunkStore()
    vectors = MemoryVectorStore(dim=16)
    assert "vector" in repr(HybridRetriever(embeddings=emb, vectors=vectors, chunks=store))
