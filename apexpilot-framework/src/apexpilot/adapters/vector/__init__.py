"""向量库实现。宿主可换成 pgvector / Qdrant / Milvus，只要满足 ``kernel.VectorStore``。

两个内置实现：

- :class:`MemoryVectorStore` —— 进程内暴力检索，零依赖；单机/测试/demo 适用，
  规模上限约「几万条 × 几百维」；
- :class:`ChromaVectorStore` —— ChromaDB 持久化，**需要 ``[chroma]`` extras**；
  装完即用、不用起外部服务，适合桌面客户端与单机部署。

后者的 ``chromadb`` 在模块内部延迟导入，所以没装 chroma 也不影响 ``import apexpilot``。
"""

from __future__ import annotations

from .chroma import ChromaVectorStore
from .memory import MemoryVectorStore

__all__ = ("ChromaVectorStore", "MemoryVectorStore")
