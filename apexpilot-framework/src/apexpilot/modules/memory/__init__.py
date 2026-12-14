"""长期记忆模块：显式写入 + 精确/语义两条召回。

默认实现只用标准库（``InMemoryStore`` + 子串降级）；嵌入与向量库由宿主注入，注入后
自动开启语义召回。
"""

from __future__ import annotations

from .extractor import (
    Candidate,
    ExtractionPolicy,
    ExtractResult,
    MemoryExtractor,
    rough_tokens,
)
from .manifest import MANIFEST
from .service import MemoryService
from .tools import make_tools

__all__ = (
    "MANIFEST",
    "Candidate",
    "ExtractResult",
    "ExtractionPolicy",
    "MemoryExtractor",
    "MemoryService",
    "make_tools",
    "rough_tokens",
)
