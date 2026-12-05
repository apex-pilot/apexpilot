"""知识库测试。逐条对应规格 §8 的 25 项。

嵌入与向量都用可控实现（``FixedEmbedding`` / 直写的向量），不用哈希嵌入算语义
相似度——那会把「检索逻辑对不对」和「哈希嵌入像不像」两件事混在一起，失败时分不清
是谁的问题。真实链路另有一条端到端用例（test_end_to_end_with_hashing）。
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, AsyncIterator, Dict, Optional, Sequence, Tuple

import pytest

from apexpilot.adapters.embedding import HashingEmbedding
from apexpilot.adapters.vector import MemoryVectorStore
from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import BaseModelProvider, ModelChunk, Usage
from apexpilot.kernel import Meter
from apexpilot.kernel.vector import DimensionMismatchError, VectorRecord, cosine_similarity
from apexpilot.modules.knowledge import (
    Chunk,
    ChunkingError,
    Document,
    EmptyQueryError,
    FixedWindowChunker,
    KeywordReranker,
    KnowledgeBase,
    KnowledgeError,
    LLMReranker,
    MemoryChunkStore,
    NoReranker,
    ParagraphChunker,
    SearchHit,
    StructureFirstChunker,
    chunker_by_name,
    reranker_by_name,
)

# ---------------------------------------------------------------- 可控桩


class FixedEmbedding:
    """按文本查表返回固定向量；未命中返回 ``default``。

    这样「哪两段更相似」完全由测试决定，不受嵌入实现质量影响。
    """

    def __init__(
        self,
        table: Optional[Dict[str, Tuple[float, ...]]] = None,
        *,
        default: Tuple[float, ...] = (1.0, 0.0, 0.0),
        model_id: str = "fixed",
    ) -> None:
        self._table = dict(table or {})
        self._default = tuple(default)
        self._model_id = model_id

    @property
    def dim(self) -> int:
        return len(self._default)

    @property
    def model_id(self) -> str:
        return self._model_id

    async def aembed(self, texts: Sequence[str]) -> Tuple[Tuple[float, ...], ...]:
        return tuple(self._table.get(text, self._default) for text in texts)


class ScriptedProvider(BaseModelProvider):
    """按脚本回复的模型，用于 LLM 重排。"""

    def __init__(self, reply: str) -> None:
        self._reply = reply
        self.calls = 0
        self.last_prompt = ""

    @property
    def model_id(self) -> str:
        return "scripted"

    async def _astream(
        self, messages: tuple[Message, ...], *, tools: tuple[Any, ...], **options: Any
    ) -> AsyncIterator[ModelChunk]:
        self.calls += 1
        self.last_prompt = messages[-1].text
        yield ModelChunk(
            delta_text=self._reply,
            usage=Usage(input_tokens=10, output_tokens=5),
            finish_reason="stop",
        )


def make_kb(
    *,
    embedding: Any = None,
    chunker: Any = None,
    reranker: Any = None,
    meter: Any = None,
) -> Tuple[KnowledgeBase, MemoryVectorStore]:
    vectors = MemoryVectorStore()
    kb = KnowledgeBase(
        embeddings=embedding or FixedEmbedding(),
        vectors=vectors,
        chunks=MemoryChunkStore(),
        chunker=chunker,
        reranker=reranker,
        meter=meter,
    )
    return kb, vectors


def hit(text: str, *, vector_score: float, index: int = 0) -> SearchHit:
    return SearchHit(
        chunk=Chunk.build("doc", index, text), score=vector_score, vector_score=vector_score
    )


# ---------------------------------------------------------------- 切分


def test_structure_first_keeps_paragraph_boundaries_1() -> None:
    text = "第一段内容。\n\n第二段内容。\n\n第三段内容。"
    drafts = StructureFirstChunker().split(text, max_chars=800, overlap=0)
    assert [draft.text for draft in drafts] == ["第一段内容。", "第二段内容。", "第三段内容。"]
    assert [draft.meta["paragraph"] for draft in drafts] == [0, 1, 2]


def test_structure_first_degrades_to_windows_for_long_paragraph_2() -> None:
    long_paragraph = "甲" * 100
    drafts = StructureFirstChunker().split(long_paragraph, max_chars=30, overlap=10)
    assert len(drafts) > 1
    assert all(draft.meta.get("parts") is True for draft in drafts)
    # 相邻块必须重叠，否则边界处的内容会两边都缺
    assert drafts[0].text[-10:] == drafts[1].text[:10]


def test_structure_first_records_markdown_heading() -> None:
    text = "## 第二节 配额\n\n配额是软上限。"
    drafts = StructureFirstChunker().split(text, max_chars=800, overlap=0)
    assert drafts[0].meta["heading"] == "第二节 配额"


def test_fixed_window_block_count_3() -> None:
    text = "x" * 100
    drafts = FixedWindowChunker().split(text, max_chars=30, overlap=10)
    # 步长 20，起点 0/20/40/60/80 → 5 块
    assert len(drafts) == 5
    assert [draft.meta["offset"] for draft in drafts] == [0, 20, 40, 60, 80]


def test_paragraph_chunker_marks_oversize_without_splitting_4() -> None:
    text = "短段。\n\n" + "长" * 100
    drafts = ParagraphChunker().split(text, max_chars=30, overlap=0)
    assert len(drafts) == 2
    assert "oversize" not in drafts[0].meta
    assert drafts[1].meta["oversize"] is True
    assert len(drafts[1].text) == 100


@pytest.mark.parametrize("text", ["", "   ", "\n\n\n"])
def test_blank_text_yields_nothing_5(text: str) -> None:
    for chunker in (StructureFirstChunker(), FixedWindowChunker(), ParagraphChunker()):
        assert chunker.split(text, max_chars=100, overlap=10) == ()


def test_overlap_must_be_smaller_than_max_chars_6() -> None:
    with pytest.raises(ChunkingError, match="overlap"):
        FixedWindowChunker().split("abc", max_chars=10, overlap=10)
    with pytest.raises(ChunkingError, match="max_chars"):
        FixedWindowChunker().split("abc", max_chars=0, overlap=0)


def test_chunker_by_name() -> None:
    assert isinstance(chunker_by_name("structure"), StructureFirstChunker)
    assert isinstance(chunker_by_name("fixed"), FixedWindowChunker)
    assert isinstance(chunker_by_name("paragraph"), ParagraphChunker)
    with pytest.raises(ChunkingError, match="未知切分策略"):
        chunker_by_name("nope")


# ---------------------------------------------------------------- 向量库


def test_dimension_mismatch_raises_7() -> None:
    store = MemoryVectorStore(dim=3)
    store.upsert([VectorRecord(id="a", vector=(1.0, 0.0, 0.0))])
    with pytest.raises(DimensionMismatchError):
        store.search((1.0, 0.0))
    with pytest.raises(DimensionMismatchError):
        store.upsert([VectorRecord(id="b", vector=(1.0, 0.0))])


def test_cosine_similarity_8() -> None:
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert cosine_similarity([1.0, 0.0], [-1.0, 0.0]) == pytest.approx(-1.0)
    # 零向量返回 0，而不是除零崩溃或误判为「完全相似」
    assert cosine_similarity([0.0, 0.0], [1.0, 0.0]) == 0.0


def test_top_k_sorts_and_truncates_9() -> None:
    store = MemoryVectorStore()
    store.upsert(
        [
            VectorRecord(id="far", vector=(0.0, 1.0)),
            VectorRecord(id="near", vector=(1.0, 0.1)),
            VectorRecord(id="mid", vector=(1.0, 1.0)),
        ]
    )
    hits = store.search((1.0, 0.0), top_k=2)
    assert [item.id for item in hits] == ["near", "mid"]
    assert hits[0].score > hits[1].score


def test_where_filter_10() -> None:
    store = MemoryVectorStore()
    store.upsert(
        [
            VectorRecord(id="a1", vector=(1.0, 0.0), meta={"doc_id": "a"}),
            VectorRecord(id="b1", vector=(1.0, 0.0), meta={"doc_id": "b"}),
        ]
    )
    hits = store.search((1.0, 0.0), top_k=5, where={"doc_id": "a"})
    assert [item.id for item in hits] == ["a1"]


def test_delete_and_count_11() -> None:
    store = MemoryVectorStore()
    store.upsert([VectorRecord(id="a", vector=(1.0,)), VectorRecord(id="b", vector=(1.0,))])
    assert store.count() == 2
    assert store.delete(["a", "missing"]) == 1
    assert store.count() == 1


# ---------------------------------------------------------------- 入库


async def test_ingest_creates_chunks_with_sequential_ids_12() -> None:
    kb, vectors = make_kb()
    result = await kb.ingest(Document(doc_id="d1", title="标题", text="甲段。\n\n乙段。"))
    assert result.chunks == 2
    assert vectors.ids() == ("d1#0", "d1#1")
    assert result.dimension == 3


async def test_reingest_replaces_old_chunks_13() -> None:
    kb, vectors = make_kb()
    await kb.ingest(Document(doc_id="d1", title="t", text="一。\n\n二。\n\n三。"))
    assert vectors.count() == 3

    await kb.ingest(Document(doc_id="d1", title="t", text="只剩一段。"))
    # 旧的三块必须全部消失——否则文档改短后，检索会返回原文里已经没有的内容
    assert vectors.count() == 1
    assert vectors.ids() == ("d1#0",)


async def test_ingest_records_metering_14() -> None:
    meter = Meter(max_events=100)
    kb, _ = make_kb(meter=meter)
    await kb.ingest(Document(doc_id="d1", title="t", text="甲。\n\n乙。"))
    entries = meter.entries()
    assert len(entries) == 1
    assert entries[0].kind == "knowledge"
    assert entries[0].name == "ingest"


async def test_empty_document_yields_zero_chunks_15() -> None:
    kb, vectors = make_kb()
    result = await kb.ingest(Document(doc_id="d1", title="t", text="   \n\n  "))
    assert result.chunks == 0
    assert result.empty is True
    assert vectors.count() == 0


async def test_ingest_rejects_wrong_embedding_count() -> None:
    """嵌入条数不符必须当场失败：那会让「第 i 块 ↔ 第 i 向量」的对应整体错位。"""

    class ShortEmbedding(FixedEmbedding):
        async def aembed(self, texts: Sequence[str]) -> Tuple[Tuple[float, ...], ...]:
            return tuple(self._default for _ in list(texts)[:-1])

    kb, _ = make_kb(embedding=ShortEmbedding())
    with pytest.raises(KnowledgeError, match="不一致"):
        await kb.ingest(Document(doc_id="d1", title="t", text="甲。\n\n乙。"))


# ---------------------------------------------------------------- 检索


async def test_search_returns_relevant_first_16() -> None:
    emb = FixedEmbedding(
        {
            "问模型网关": (1.0, 0.0, 0.0),
            "模型网关按调用方路由": (1.0, 0.0, 0.0),
            "今天天气不错": (0.0, 1.0, 0.0),
        }
    )
    kb, _ = make_kb(embedding=emb, reranker=NoReranker())
    await kb.ingest(Document(doc_id="d1", title="t", text="模型网关按调用方路由"))
    await kb.ingest(Document(doc_id="d2", title="t", text="今天天气不错"))

    hits = await kb.search("问模型网关", top_k=2)
    assert hits[0].chunk.doc_id == "d1"
    assert hits[0].score >= hits[-1].score


async def test_hits_are_self_describing_17() -> None:
    kb, _ = make_kb(reranker=NoReranker())
    await kb.ingest(Document(doc_id="d1", title="我的文档", text="甲段内容"))
    hits = await kb.search("甲段", top_k=1)
    got = hits[0].chunk
    # 只给文本、让调用方自己回原文里搜，等于把溯源成本转嫁给每个使用者
    assert got.doc_id == "d1"
    assert got.index == 0
    assert got.chunk_id == "d1#0"
    assert got.text == "甲段内容"
    assert got.meta["title"] == "我的文档"


async def test_orphan_vector_is_skipped_18() -> None:
    """向量在、原文不在 → 跳过，不返回空 text。"""
    kb, vectors = make_kb(reranker=NoReranker())
    await kb.ingest(Document(doc_id="d1", title="t", text="正常内容"))
    vectors.upsert([VectorRecord(id="ghost#0", vector=(1.0, 0.0, 0.0), meta={})])

    hits = await kb.search("正常内容", top_k=5)
    assert all(item.chunk.chunk_id != "ghost#0" for item in hits)
    assert all(item.chunk.text for item in hits)


async def test_candidates_widen_the_pool_19() -> None:
    """粗召回集合必须大于最终结果，否则重排没有可筛选的余地。"""
    recorded: Dict[str, int] = {}

    class CountingStore(MemoryVectorStore):
        def search(self, vector, *, top_k=5, where=None):
            recorded["top_k"] = top_k
            return super().search(vector, top_k=top_k, where=where)

    vectors = CountingStore()
    kb = KnowledgeBase(
        embeddings=FixedEmbedding(),
        vectors=vectors,
        chunks=MemoryChunkStore(),
        reranker=NoReranker(),
    )
    await kb.ingest(Document(doc_id="d1", title="t", text="内容"))

    await kb.search("q", top_k=3)
    assert recorded["top_k"] == max(3 * 4, 20)
    await kb.search("q", top_k=3, candidates=7)
    assert recorded["top_k"] == 7


async def test_keyword_rerank_distinguishes_similar_tokens_20() -> None:
    """向量分相同时，字面更贴近的那个该排前面。"""
    reranker = KeywordReranker(vector_weight=0.0, keyword_weight=1.0)
    hits = (
        hit("GPT-4 是上一代模型，支持工具调用", vector_score=0.9),
        hit("GPT-4o 是新一代多模态模型", vector_score=0.9, index=1),
    )
    ranked = await reranker.arerank("GPT-4o", hits, top_k=2)
    assert "GPT-4o" in ranked[0].chunk.text
    assert ranked[0].rerank_score is not None


async def test_no_reranker_truncates_21() -> None:
    hits = tuple(hit(f"第{i}段", vector_score=1.0 - i * 0.1, index=i) for i in range(5))
    ranked = await NoReranker().arerank("查询", hits, top_k=2)
    assert len(ranked) == 2
    assert ranked[0].chunk.index == 0


async def test_llm_reranker_orders_by_model_score_22() -> None:
    hits = (
        hit("普通内容", vector_score=0.9),
        hit("最相关内容", vector_score=0.1, index=1),
    )
    provider = ScriptedProvider('[{"id": 1, "score": 2}, {"id": 2, "score": 9}]')
    reranker = LLMReranker(provider)

    ranked = await reranker.arerank("查询", hits, top_k=2)

    assert provider.calls == 1
    assert ranked[0].chunk.text == "最相关内容"      # 向量分低但模型给分高
    assert ranked[0].score == pytest.approx(0.9)     # 9/10


async def test_llm_reranker_survives_bad_output_22b() -> None:
    """模型输出解析不了时保持原顺序，不抛错也不虚构分数。"""
    hits = (hit("甲", vector_score=0.8), hit("乙", vector_score=0.5, index=1))
    reranker = LLMReranker(ScriptedProvider("抱歉，我无法完成这个任务"))
    ranked = await reranker.arerank("查询", hits, top_k=2)
    assert [item.chunk.text for item in ranked] == ["甲", "乙"]
    assert all(item.rerank_score is None for item in ranked)


async def test_search_records_metering_23() -> None:
    meter = Meter(max_events=100)
    kb, _ = make_kb(meter=meter, reranker=NoReranker())
    await kb.ingest(Document(doc_id="d1", title="t", text="内容"))
    await kb.search("内容")
    names = [entry.name for entry in meter.entries()]
    assert "search" in names


# ---------------------------------------------------------------- 边界


async def test_empty_knowledge_base_returns_nothing_24() -> None:
    kb, _ = make_kb()
    assert await kb.search("随便问点什么") == ()


async def test_empty_query_raises_25() -> None:
    kb, _ = make_kb()
    with pytest.raises(EmptyQueryError):
        await kb.search("   ")


# ---------------------------------------------------------------- 端到端


async def test_end_to_end_with_hashing_embedding() -> None:
    """真实零依赖链路：哈希嵌入 + 内存向量库 + 关键词重排。"""
    kb, vectors = make_kb(embedding=HashingEmbedding(dim=512))
    await kb.ingest(
        Document(
            doc_id="guide",
            title="模型网关指南",
            text=(
                "## 配额\n配额按 token 计数，窗口与累计两档同时生效。\n\n"
                "## 路由\n路由表把调用方请求的名字映射到具体 provider。"
            ),
        )
    )
    assert vectors.count() == 2

    hits = await kb.search("配额怎么算", top_k=2)
    assert hits
    assert "配额" in hits[0].chunk.text
    # 溯源信息一路带到结果里
    assert hits[0].chunk.meta["heading"] == "配额"
    assert hits[0].chunk.meta["title"] == "模型网关指南"

    stats = kb.stats()
    assert stats.documents == 1
    assert stats.chunks == 2
    assert stats.consistent is True


async def test_stats_reports_inconsistency_after_orphan() -> None:
    kb, vectors = make_kb()
    await kb.ingest(Document(doc_id="d1", title="t", text="内容"))
    vectors.upsert([VectorRecord(id="ghost#0", vector=(1.0, 0.0, 0.0), meta={})])
    stats = kb.stats()
    assert stats.chunks == 1
    assert stats.vectors == 2
    assert stats.consistent is False


def test_reranker_by_name() -> None:
    assert isinstance(reranker_by_name("keyword"), KeywordReranker)
    assert isinstance(reranker_by_name("none"), NoReranker)
    assert isinstance(reranker_by_name("llm", provider=ScriptedProvider("[]")), LLMReranker)
    with pytest.raises(ValueError, match="需要"):
        reranker_by_name("llm")
    with pytest.raises(ValueError, match="未知重排策略"):
        reranker_by_name("nope")


def test_search_hit_is_immutable_and_replaceable() -> None:
    original = hit("甲", vector_score=0.5)
    updated = replace(original, score=0.9, rerank_score=0.9)
    assert original.score == 0.5
    assert updated.score == 0.9
