"""嵌入实现。宿主可换成 OpenAI / bge / 本地服务，只要满足 ``kernel.EmbeddingProvider``。"""

from __future__ import annotations

from .hashing import HashingEmbedding

__all__ = ("HashingEmbedding",)
