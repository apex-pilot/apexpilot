"""知识库编排：切分 → 嵌入 → 入库 → 检索 → 重排。

四步都可换实现，这个类只负责把它们按正确顺序连起来，并守住两条顺序约束：

1. **先删旧块再写新块**：同 doc_id 重复入库是替换，不是追加。不做「覆盖」的假象
   ——否则文档改短之后，旧的尾部块会留下来，检索时出现「原文里已经没有的内容」。
2. **先建 chunk 记录再写向量**：反过来的话，向量写成功而文本写失败会留下孤儿向量
   （检索得到、取不出原文）。这类数据不报错、只在引用里表现为空白，极难查。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

from ...kernel.embedding import EmbeddingProvider
from ...kernel.metering import Meter
from ...kernel.vector import VectorRecord, VectorStore
from .chunking import ChunkingStrategy, default_chunker
from .errors import EmptyQueryError, KnowledgeError
from .models import Chunk, Document, IngestResult, SearchHit
from .rerank import Reranker, default_reranker
from .stores import ChunkStore, DocSummary

__all__ = ("KnowledgeBase", "KnowledgeStats")


@dataclass(frozen=True)
class KnowledgeStats:
    """知识库概况（面板与运维用）。"""

    documents: int
    chunks: int
    vectors: int
    dimension: Optional[int]
    embedding_model: str
    chunker: str
    reranker: str
    docs: Tuple[DocSummary, ...] = ()

    @property
    def consistent(self) -> bool:
        """块数与向量数是否一致。不一致说明入库中途失败过。"""
        return self.chunks == self.vectors


class KnowledgeBase:
    """知识库。

    三个存储都是注入的：嵌入（会走网络）、向量库（本地或远端）、块文本（本地或
    关系库）。本类不持有任何连接，也不建全局状态——同一个进程里可以有多个知识库
    实例互不干扰（架构 §4 的实例隔离）。
    """

    __slots__ = ("_chunker", "_chunks", "_embeddings", "_meter", "_reranker", "_vectors")

    def __init__(
        self,
        *,
        embeddings: EmbeddingProvider,
        vectors: VectorStore,
        chunks: ChunkStore,
        chunker: Optional[ChunkingStrategy] = None,
        reranker: Optional[Reranker] = None,
        meter: Optional[Meter] = None,
    ) -> None:
        if embeddings is None or not callable(getattr(embeddings, "aembed", None)):
            raise TypeError("embeddings 必须实现 aembed()")
        if vectors is None or not callable(getattr(vectors, "search", None)):
            raise TypeError("vectors 必须实现 search()")
        if chunks is None or not callable(getattr(chunks, "save", None)):
            raise TypeError("chunks 必须实现 save()")
        self._embeddings = embeddings
        self._vectors = vectors
        self._chunks = chunks
        self._chunker = chunker or default_chunker()
        self._reranker = reranker or default_reranker()
        self._meter = meter

    # ------------------------------------------------------------------ 入库
    async def ingest(
        self,
        document: Document,
        *,
        max_chars: int = 800,
        overlap: int = 100,
    ) -> IngestResult:
        """切分并入库。同一 ``doc_id`` 会被整体替换。"""
        drafts = self._chunker.split(document.text, max_chars=max_chars, overlap=overlap)

        # 即使这次切出 0 块，也要把旧块清掉——「把文档改成空白」是合法操作，
        # 不清的话旧内容会永远留在库里，用户以为已经删了
        self.delete(document.doc_id)
        if not drafts:
            self._record("ingest.empty")
            return IngestResult(
                doc_id=document.doc_id, chunks=0, dimension=self._embeddings.dim
            )

        base_meta = dict(document.meta)
        base_meta["title"] = document.title
        chunks = tuple(
            # 块自己的定位信息（paragraph / heading / offset）优先于文档级 meta：
            # 同名 key 时更具体的那一层该赢
            Chunk.build(document.doc_id, index, draft.text, {**base_meta, **draft.meta})
            for index, draft in enumerate(drafts)
        )

        vectors = await self._embeddings.aembed([chunk.text for chunk in chunks])
        if len(vectors) != len(chunks):
            # 条数不符会让「第 i 个 chunk 对应第 i 个向量」失效，检索时表现为
            # 「搜到了别的段落」——这种错位必须当场失败
            raise KnowledgeError(
                f"嵌入条数与块数不一致：块 {len(chunks)} 条，向量 {len(vectors)} 条"
            )
        dimension = self._embeddings.dim
        for index, vector in enumerate(vectors):
            if len(vector) != dimension:
                raise KnowledgeError(
                    f"第 {index} 条向量维度为 {len(vector)}，与 model_id="
                    f"{self._embeddings.model_id!r} 声明的 {dimension} 不符"
                )

        self._chunks.save(chunks)
        self._vectors.upsert(
            [
                VectorRecord(id=chunk.chunk_id, vector=vector, meta={"doc_id": chunk.doc_id})
                for chunk, vector in zip(chunks, vectors)
            ]
        )

        self._record("ingest")
        return IngestResult(doc_id=document.doc_id, chunks=len(chunks), dimension=dimension)

    def delete(self, doc_id: str) -> int:
        """删除一整篇文档（块 + 向量），返回删除的块数。"""
        existing = self._chunks.list(doc_id)
        removed = self._chunks.delete_doc(doc_id)
        if existing:
            self._vectors.delete([chunk.chunk_id for chunk in existing])
        return removed

    # ------------------------------------------------------------------ 检索
    async def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        candidates: Optional[int] = None,
    ) -> Tuple[SearchHit, ...]:
        """检索。先粗召回 ``candidates`` 条，再重排到 ``top_k`` 条。"""
        if query is None or not str(query).strip():
            raise EmptyQueryError("查询不能为空：空查询几乎一定是调用方拼参数出的 bug")
        if top_k <= 0:
            raise ValueError(f"top_k 必须为正数，当前为 {top_k}")
        # 粗召回集合要比最终结果大，否则重排没有可筛选的余地，等于只做了个排序
        wanted = candidates if candidates is not None else max(top_k * 4, 20)
        wanted = max(wanted, top_k)

        (query_vector,) = await self._embeddings.aembed([query])
        raw_hits = self._vectors.search(query_vector, top_k=wanted)

        survivor_list: list[SearchHit] = []
        orphans = 0
        for hit in raw_hits:
            chunk = self._chunks.get(hit.id)
            if chunk is None:
                # 孤儿向量：向量在、原文不在。跳过并计数，而不是返回空文本
                orphans += 1
                continue
            survivor_list.append(
                SearchHit(chunk=chunk, score=hit.score, vector_score=hit.score)
            )
        if orphans:
            self._record("search.orphan", count=orphans)

        results = await self._reranker.arerank(query, tuple(survivor_list), top_k=top_k)
        self._record("search")
        return results

    # ------------------------------------------------------------------ 概况
    def stats(self) -> KnowledgeStats:
        docs = self._chunks.docs()
        return KnowledgeStats(
            documents=len(docs),
            chunks=self._chunks.count(),
            vectors=self._vectors.count(),
            dimension=getattr(self._vectors, "dim", None),
            embedding_model=self._embeddings.model_id,
            chunker=type(self._chunker).__name__,
            reranker=type(self._reranker).__name__,
            docs=docs,
        )

    # ------------------------------------------------------------------ 内部
    def _record(self, action: str, *, count: int = 1) -> None:
        if self._meter is None:
            return
        self._meter.record_usage("knowledge", action, calls=count, ok=True)
