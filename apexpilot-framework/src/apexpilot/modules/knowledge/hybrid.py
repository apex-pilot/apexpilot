"""混合检索：向量 + 关键词，用 RRF 融合。

## 为什么需要它

:class:`~apexpilot.modules.knowledge.service.KnowledgeBase` 只有**向量**一条召回路径。
在默认配置下（``HashingEmbedding``）这条路径只有词面能力，而同义改写、缩略语、
中英混排这些真实查询恰恰是词面检索的死角。

补一条 **BM25 关键词**召回，再用 **RRF** 融合两路排名，是 RAG 里性价比最高的做法：

- 不需要模型、不需要调参、只用标准库；
- 两路各自排序后**只合并名次**，不合并分数——这正好绕开「余弦 ~1 与 BM25 ~15
  不在一个量纲上，加权求和必须调参」这个坑；
- 对默认 hash embedding 的提升尤其明显：向量路抓词形，关键词路抓完整词命中。

## RRF 的公式与选择

``score(d) = Σ_i 1 / (k + rank_i(d))``，``k`` 默认 60（原论文取值）。

只依赖**名次**是它最大的优点：任何一路的分数尺度变了（换 embedding 模型、
换个向量库实现），融合结果都不会突然跑偏。

## 不做什么

不做学习型融合（需要标注数据）、不做跨语言改写（需要翻译模型）、不自动调
``k``。查询改写只给**协议 + 一个透传实现**：真改写要调模型，而「调哪个模型、
用什麼提示词」是产品决策，不该由框架替你定。
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Awaitable, Callable, Protocol, Sequence, Tuple

from ...kernel.embedding import EmbeddingProvider
from ...kernel.vector import VectorStore
from .models import SearchHit
from .rerank import Reranker, default_reranker
from .stores import ChunkStore

__all__ = (
    "BM25Index",
    "CallableRewriter",
    "HybridRetriever",
    "IdentityRewriter",
    "QueryRewriter",
    "rrf_fuse",
)

#: RRF 的平滑常数（原论文 60）。越小越偏向头部结果，越大越平均。
_DEFAULT_RRF_K = 60

_WORD = re.compile(r"[a-z0-9_]{2,}")
_SPACE = re.compile(r"\s+")


# --------------------------------------------------------------------- RRF


def rrf_fuse(
    rankings: Sequence[Sequence[str]],
    *,
    k: int = _DEFAULT_RRF_K,
) -> dict[str, float]:
    """把多路「已按相关度排好序的 id 列表」融成一个分数表。

    :param rankings: 每路一个 id 序列，**下标即名次**（0 是最相关的）。
    :param k: 平滑常数，必须为正。

    返回 ``{id: 融合分}``，分高者优先。同一 id 在多路出现会累加。

    跨路重复是加分项而不是去重项：一条 chunk 既被向量路排第 1、又被关键词路
    排第 3，它就该比只被一路排第 1 的更靠前——这正是融合想表达的意思。
    """
    if k <= 0:
        raise ValueError(f"RRF 的 k 必须为正数，当前 {k!r}")
    fused: dict[str, float] = {}
    for ranking in rankings:
        for rank, item_id in enumerate(ranking):
            if not item_id:
                continue
            fused[item_id] = fused.get(item_id, 0.0) + 1.0 / (k + rank)
    return fused


# --------------------------------------------------------------------- 分词


def _tokenize(text: str) -> list[str]:
    """只用标准库的分词：英文/数字按词，中日韩按字符 bigram。

    中文没有空格分词，而引入 jieba 会破 ``dependencies = []``。字符 bigram 是
    「只用标准库时最实用的近似」——`HashingEmbedding` 用的也是同一招，两路在这一点
    上口径一致，融合结果才不会一边偏向英文、一边偏向中文。
    """
    lowered = text.lower()
    tokens = _WORD.findall(lowered)
    compact = _SPACE.sub("", lowered)
    tokens.extend(compact[i : i + 2] for i in range(len(compact) - 1))
    return tokens


class BM25Index:
    """内存版 BM25。

    只存统计量（词频、文档频率、长度），不存原文——原文在 ``ChunkStore`` 里，
    重复存一份迟早两处不一致。

    :param k1: 词频饱和参数，默认 1.5。
    :param b: 长度归一化强度，默认 0.75（0 = 不归一，1 = 完全归一）。
    """

    __slots__ = ("_k1", "_b", "_tf", "_df", "_len", "_total_len")

    def __init__(self, *, k1: float = 1.5, b: float = 0.75) -> None:
        if k1 <= 0:
            raise ValueError(f"k1 必须为正数，当前 {k1!r}")
        if not (0.0 <= b <= 1.0):
            raise ValueError(f"b 必须在 0..1，当前 {b!r}")
        self._k1 = k1
        self._b = b
        self._tf: dict[str, Counter[str]] = {}
        self._df: Counter[str] = Counter()
        self._len: dict[str, int] = {}
        self._total_len = 0

    # ------------------------------------------------------------------ 维护
    def add(self, chunk_id: str, text: str) -> None:
        """加入或**替换**一条。同 id 重复 add 不会把词频叠加上去。"""
        if chunk_id in self._tf:
            self.remove([chunk_id])
        tokens = _tokenize(text or "")
        counts = Counter(tokens)
        self._tf[chunk_id] = counts
        self._len[chunk_id] = len(tokens)
        self._total_len += len(tokens)
        for token in counts:
            self._df[token] += 1

    def remove(self, chunk_ids: Sequence[str]) -> int:
        removed = 0
        for chunk_id in chunk_ids:
            counts = self._tf.pop(chunk_id, None)
            if counts is None:
                continue
            removed += 1
            length = self._len.pop(chunk_id, 0)
            self._total_len -= length
            for token in counts:
                self._df[token] -= 1
                if self._df[token] <= 0:
                    del self._df[token]
        return removed

    def clear(self) -> None:
        self._tf.clear()
        self._df.clear()
        self._len.clear()
        self._total_len = 0

    @property
    def size(self) -> int:
        return len(self._tf)

    # ------------------------------------------------------------------ 检索
    def search(self, query: str, *, top_k: int = 10) -> list[tuple[str, float]]:
        """返回 ``[(chunk_id, score)]``，按分降序。空查询返回空列表。"""
        if top_k <= 0:
            raise ValueError(f"top_k 必须为正数，当前 {top_k!r}")
        query_tokens = _tokenize(query or "")
        if not query_tokens or not self._tf:
            return []

        total_docs = len(self._tf)
        avgdl = (self._total_len / total_docs) if total_docs else 0.0
        if avgdl <= 0:
            return []

        scores: dict[str, float] = {}
        for token in set(query_tokens):
            df = self._df.get(token, 0)
            if df == 0:
                continue
            # 标准 BM25 idf，加 1 避免出现负分（df 接近总数时 log 会变负）
            idf = math.log(1.0 + (total_docs - df + 0.5) / (df + 0.5))
            for chunk_id, counts in self._tf.items():
                tf = counts.get(token, 0)
                if tf == 0:
                    continue
                dl = self._len[chunk_id]
                denom = tf + self._k1 * (1.0 - self._b + self._b * dl / avgdl)
                scores[chunk_id] = scores.get(chunk_id, 0.0) + idf * (
                    tf * (self._k1 + 1.0) / denom
                )

        ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
        return ranked[:top_k]


# --------------------------------------------------------------------- 查询改写


class QueryRewriter(Protocol):
    """查询改写协议。实现方不得抛异常影响检索主流程（异常会被吞掉并退回原查询）。"""

    async def arewrite(self, query: str) -> str: ...


class IdentityRewriter:
    """不改写。默认就是它——「没有改写」是合法配置，不是缺陷。"""

    async def arewrite(self, query: str) -> str:
        return query


class CallableRewriter:
    """把任意 ``async (query) -> str`` 包成 :class:`QueryRewriter`。

    这样接 LLM 改写不必依赖具体 provider：调用方自己决定用哪个模型、什么提示词，
    SDK 只负责在检索前调一次、并保证失败时退回原查询。
    """

    __slots__ = ("_fn", "_fallback")

    def __init__(
        self,
        fn: Callable[[str], Awaitable[str]],
        *,
        fallback_to_original: bool = True,
    ) -> None:
        self._fn = fn
        self._fallback = fallback_to_original

    async def arewrite(self, query: str) -> str:
        try:
            rewritten = await self._fn(query)
        except Exception:  # noqa: BLE001 - 改写失败不该让检索整体失败
            if self._fallback:
                return query
            raise
        return (rewritten or "").strip() or query


# --------------------------------------------------------------------- 混合检索


class HybridRetriever:
    """向量 + 关键词两路召回，RRF 融合后再重排。

    :param embeddings: 向量化实现。
    :param vectors: 向量库。
    :param chunks: 块文本存储（融合后按 id 回查原文）。
    :param keyword_index: BM25 索引。不传则退化为纯向量检索（与 ``KnowledgeBase`` 行为一致）。
    :param reranker: 重排器。不传用默认（关键词重排）。
    :param rewriter: 查询改写器。不传则不改写。
    :param rrf_k: RRF 平滑常数。
    """

    __slots__ = (
        "_embeddings",
        "_vectors",
        "_chunks",
        "_keyword",
        "_reranker",
        "_rewriter",
        "_rrf_k",
    )

    def __init__(
        self,
        *,
        embeddings: EmbeddingProvider,
        vectors: VectorStore,
        chunks: ChunkStore,
        keyword_index: BM25Index | None = None,
        reranker: Reranker | None = None,
        rewriter: QueryRewriter | None = None,
        rrf_k: int = _DEFAULT_RRF_K,
    ) -> None:
        if embeddings is None or not callable(getattr(embeddings, "aembed", None)):
            raise TypeError("embeddings 必须实现 aembed()")
        if vectors is None or not callable(getattr(vectors, "search", None)):
            raise TypeError("vectors 必须实现 search()")
        if chunks is None or not callable(getattr(chunks, "get", None)):
            raise TypeError("chunks 必须实现 get()")
        if rrf_k <= 0:
            raise ValueError(f"rrf_k 必须为正数，当前 {rrf_k!r}")
        self._embeddings = embeddings
        self._vectors = vectors
        self._chunks = chunks
        self._keyword = keyword_index
        self._reranker = reranker or default_reranker()
        self._rewriter = rewriter or IdentityRewriter()
        self._rrf_k = rrf_k

    @property
    def has_keyword_channel(self) -> bool:
        return self._keyword is not None and self._keyword.size > 0

    async def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        candidates: int | None = None,
    ) -> Tuple[SearchHit, ...]:
        """检索。两路各取 ``candidates`` 条，融合后再重排到 ``top_k``。"""
        if not query or not str(query).strip():
            raise ValueError("查询不能为空：空查询几乎一定是调用方拼参数出的 bug")
        if top_k <= 0:
            raise ValueError(f"top_k 必须为正数，当前 {top_k}")

        wanted = candidates if candidates is not None else max(top_k * 4, 20)
        wanted = max(wanted, top_k)

        effective_query = await self._safe_rewrite(str(query).strip())

        # 路 1：向量
        vector_ranked: list[str] = []
        vector_scores: dict[str, float] = {}
        (query_vector,) = await self._embeddings.aembed([effective_query])
        for hit in self._vectors.search(query_vector, top_k=wanted):
            # 余弦 ≤ 0 表示正交或相反——它「不相关」，不是「相关性很低」。
            # 放进来只会让 RRF 给一条毫无关系的块加分（名次本身也是分），
            # 最后靠重排也救不回来。与 MemoryService 的口径保持一致。
            if hit.score <= 0.0:
                continue
            vector_ranked.append(hit.id)
            vector_scores[hit.id] = hit.score

        # 路 2：关键词
        keyword_ranked: list[str] = []
        if self._keyword is not None:
            keyword_ranked = [cid for cid, _ in self._keyword.search(effective_query, top_k=wanted)]

        fused = rrf_fuse([vector_ranked, keyword_ranked], k=self._rrf_k)
        if not fused:
            return ()

        ordered = sorted(fused.items(), key=lambda item: (-item[1], item[0]))
        survivors: list[SearchHit] = []
        for chunk_id, score in ordered:
            chunk = self._chunks.get(chunk_id)
            if chunk is None:
                # 孤儿：索引里有、正文已删。跳过而不是报错——一次正常删除
                # 不该让之后的每次检索都崩
                continue
            survivors.append(
                SearchHit(
                    chunk=chunk,
                    score=score,
                    vector_score=vector_scores.get(chunk_id),
                )
            )
            if len(survivors) >= wanted:
                break

        if not survivors:
            return ()
        return await self._reranker.arerank(effective_query, tuple(survivors), top_k=top_k)

    async def _safe_rewrite(self, query: str) -> str:
        """改写失败退回原查询——检索不该因为一次改写请求失败而整体不可用。"""
        try:
            rewritten = await self._rewriter.arewrite(query)
        except Exception:  # noqa: BLE001
            return query
        return (rewritten or "").strip() or query

    def __repr__(self) -> str:
        channels = "vector+keyword" if self.has_keyword_channel else "vector"
        return f"HybridRetriever(channels={channels}, rrf_k={self._rrf_k})"
