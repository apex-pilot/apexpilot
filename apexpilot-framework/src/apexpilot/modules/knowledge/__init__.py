"""知识库模块：切分 → 向量化 → 检索 → 重排。

默认实现全部零依赖（结构优先切分 + 关键词重排），嵌入与向量库由宿主注入——
架构把 ``vector`` 列为 L0 七个可替换实现之一，这里只消费它的形状。
"""

from __future__ import annotations

from .chunking import (
    ChunkingStrategy,
    FixedWindowChunker,
    ParagraphChunker,
    StructureFirstChunker,
    chunker_by_name,
    default_chunker,
    split_paragraphs,
)
from .errors import (
    ChunkingError,
    EmptyQueryError,
    KnowledgeError,
    MissingChunkError,
)
from .manifest import MANIFEST
from .models import Chunk, ChunkDraft, Document, IngestResult, SearchHit
from .rerank import (
    KeywordReranker,
    LLMReranker,
    NoReranker,
    Reranker,
    default_reranker,
    reranker_by_name,
)
from .service import KnowledgeBase, KnowledgeStats
from .stores import ChunkStore, DocSummary, MemoryChunkStore, SqlChunkStore

__all__ = (
    "MANIFEST",
    "Chunk",
    "ChunkDraft",
    "ChunkStore",
    "ChunkingError",
    "ChunkingStrategy",
    "DocSummary",
    "Document",
    "EmptyQueryError",
    "FixedWindowChunker",
    "IngestResult",
    "KeywordReranker",
    "KnowledgeBase",
    "KnowledgeError",
    "KnowledgeStats",
    "LLMReranker",
    "MemoryChunkStore",
    "MissingChunkError",
    "NoReranker",
    "ParagraphChunker",
    "Reranker",
    "SearchHit",
    "SqlChunkStore",
    "StructureFirstChunker",
    "chunker_by_name",
    "default_chunker",
    "default_reranker",
    "reranker_by_name",
    "split_paragraphs",
)
