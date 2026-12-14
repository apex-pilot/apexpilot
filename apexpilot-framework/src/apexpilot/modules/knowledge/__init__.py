"""知识库模块：切分 → 向量化 → 检索 → 重排。

默认实现全部只用标准库（结构优先切分 + 关键词重排），嵌入与向量库由宿主注入——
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
    ParserUnavailableError,
    UnsupportedFormatError,
)
from .hybrid import (
    BM25Index,
    CallableRewriter,
    HybridRetriever,
    IdentityRewriter,
    QueryRewriter,
    rrf_fuse,
)
from .manifest import MANIFEST
from .models import Chunk, ChunkDraft, Document, IngestResult, SearchHit
from .parsers import (
    EXTRAS_HINT,
    DocumentParser,
    DocxParser,
    HtmlParser,
    ParsedBlock,
    ParsedDocument,
    ParserRegistry,
    PdfParser,
    TextParser,
    default_registry,
)
from .rerank import (
    HttpReranker,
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
    "BM25Index",
    "CallableRewriter",
    "EXTRAS_HINT",
    "HybridRetriever",
    "IdentityRewriter",
    "MANIFEST",
    "QueryRewriter",
    "rrf_fuse",
    "Chunk",
    "ChunkDraft",
    "ChunkStore",
    "ChunkingError",
    "ChunkingStrategy",
    "DocSummary",
    "DocxParser",
    "Document",
    "DocumentParser",
    "EmptyQueryError",
    "FixedWindowChunker",
    "HtmlParser",
    "HttpReranker",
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
    "ParsedBlock",
    "ParsedDocument",
    "ParserRegistry",
    "ParserUnavailableError",
    "PdfParser",
    "Reranker",
    "SearchHit",
    "SqlChunkStore",
    "StructureFirstChunker",
    "TextParser",
    "UnsupportedFormatError",
    "chunker_by_name",
    "default_chunker",
    "default_registry",
    "default_reranker",
    "reranker_by_name",
    "split_paragraphs",
)
