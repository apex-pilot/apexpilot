"""向量库实现。宿主可换成 pgvector / Qdrant / Milvus，只要满足 ``kernel.VectorStore``。

两个内置实现，按「要不要起服务」选：

- :class:`MemoryVectorStore` —— 进程内暴力检索，只用标准库；单机/测试/demo 适用，
  规模上限约「几万条 × 几百维」；
- :class:`ChromaVectorStore` —— ChromaDB 嵌入式持久化，**需要 ``[chroma]`` extras**；
  装完即用、不用起外部服务，适合单机部署与嵌入式形态；
- :class:`MilvusVectorStore` —— Milvus 服务端，**需要 ``[milvus]`` extras**；
  适合规模上去之后的部署，**不是默认选择**（完整版要起 etcd+minio，
  Lite 版不支持 Windows）。

后两者的重依赖都在模块内部延迟导入，所以没装也不影响 ``import apexpilot``。
"""

from __future__ import annotations

from .chroma import ChromaVectorStore
from .memory import MemoryVectorStore
from .milvus import MilvusVectorStore

__all__ = ("ChromaVectorStore", "MemoryVectorStore", "MilvusVectorStore")
