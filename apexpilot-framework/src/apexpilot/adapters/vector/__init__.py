"""向量库实现。宿主可换成 pgvector / Qdrant / Milvus，只要满足 ``kernel.VectorStore``。"""

from __future__ import annotations

from .memory import MemoryVectorStore

__all__ = ("MemoryVectorStore",)
