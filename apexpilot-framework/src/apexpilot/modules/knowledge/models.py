"""知识库的数据模型。

三个对象的主线：``Document``（原文）→ ``Chunk``（可检索的最小单位）→ ``SearchHit``
（带溯源与分数的检索结果）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

__all__ = ("Chunk", "ChunkDraft", "Document", "IngestResult", "SearchHit")


@dataclass(frozen=True)
class Document:
    """一篇待入库的文档。

    ``text`` 是纯文本。PDF/Word/HTML 的解析属于宿主——SDK 收 ``str``，不背一堆
    格式依赖（规格 §7）。
    """

    doc_id: str
    title: str
    text: str
    meta: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.doc_id or not self.doc_id.strip():
            raise ValueError("Document.doc_id 不能为空：块 id 与溯源都靠它")
        object.__setattr__(self, "meta", dict(self.meta))


@dataclass(frozen=True)
class ChunkDraft:
    """切分产出。还没有 doc_id 与序号——那是入库时统一编的。"""

    text: str
    meta: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "meta", dict(self.meta))


@dataclass(frozen=True)
class Chunk:
    """一个可检索的文本块。

    ``chunk_id`` 形如 ``"{doc_id}#{index}"``。**它必须能独立定位**：检索结果交给
    调用方后，凭 chunk_id / doc_id / index 就能回到原文的那一段，不需要再搜一遍。
    """

    chunk_id: str
    doc_id: str
    index: int
    text: str
    meta: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.index < 0:
            raise ValueError(f"Chunk.index 不能为负，当前为 {self.index}")
        object.__setattr__(self, "meta", dict(self.meta))

    @classmethod
    def build(
        cls, doc_id: str, index: int, text: str, meta: Mapping[str, Any] | None = None
    ) -> "Chunk":
        return cls(
            chunk_id=f"{doc_id}#{index}",
            doc_id=doc_id,
            index=index,
            text=text,
            meta=dict(meta or {}),
        )


@dataclass(frozen=True)
class SearchHit:
    """一条检索结果。

    ``score`` 是最终排序分（大者优先）。``vector_score`` 与 ``rerank_score`` 保留
    中间值，是为了让调用方（和试验台面板）能看出「是向量就没找到，还是重排把它压
    下去了」——只有最终分数时，这类问题无从诊断。
    """

    chunk: Chunk
    score: float
    vector_score: Optional[float] = None
    rerank_score: Optional[float] = None


@dataclass(frozen=True)
class IngestResult:
    """入库结果。"""

    doc_id: str
    chunks: int
    dimension: int

    @property
    def empty(self) -> bool:
        return self.chunks == 0
