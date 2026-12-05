"""向量存储接口（SPI）与计算工具。

架构 §2 把 ``vector`` 列为 L0 的七个可替换实现之一：宿主可以用 pgvector、Milvus、
Qdrant，SDK 只认这个形状。kernel 自带一个内存实现放在 ``adapters/vector``。

**为什么同步**：向量库操作是本地内存或数据库读写，不需要 await。让它 async 只会让
每次检索多一次事件循环往返，而且逼所有调用方进 async 上下文。嵌入是 async，
向量存储是 sync——这个不对称是刻意的。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence, Tuple, runtime_checkable

__all__ = (
    "DimensionMismatchError",
    "VectorError",
    "VectorHit",
    "VectorRecord",
    "VectorStore",
    "cosine_similarity",
)


class VectorError(Exception):
    """向量操作失败。``str(exc)`` 形如 ``vector: 说明``。"""

    code = "vector"

    def __init__(self, message: str) -> None:
        super().__init__(f"{self.code}: {message}")


class DimensionMismatchError(VectorError):
    """维度不一致。

    单独一类而不是并进 ``VectorError``：这个错误的成因非常具体——通常是「换过
    嵌入模型但没重新入库」。静默截断或补齐会让检索结果全错且不报错，那比直接
    失败糟糕得多。
    """

    code = "vector_dimension_mismatch"

    def __init__(self, expected: int, actual: int) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"向量维度不一致：库内为 {expected}，传入为 {actual}。"
            "换过嵌入模型就要整库重建，不能混用"
        )


@dataclass(frozen=True)
class VectorRecord:
    """一条待写入的向量。"""

    id: str
    vector: Tuple[float, ...]
    meta: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.id or not self.id.strip():
            raise VectorError("VectorRecord.id 不能为空：检索结果要靠它回查原文")
        object.__setattr__(self, "vector", tuple(float(item) for item in self.vector))
        if not self.vector:
            raise VectorError(f"向量不能为空（id={self.id!r}）")


@dataclass(frozen=True)
class VectorHit:
    """一条检索结果。``score`` 是余弦相似度，越大越相关。"""

    id: str
    score: float
    meta: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class VectorStore(Protocol):
    """最近邻检索。

    ``where`` 只做**等值**过滤（如 ``{"doc_id": "x"}``）。不发明通用查询语法：
    需要复杂过滤的场景应当直接换后端，而不是让 SDK 造一个半吊子 DSL。
    """

    def upsert(self, items: Sequence[VectorRecord]) -> int:
        """写入或覆盖，返回写入条数。同一 id 重复写入是覆盖，不是报错。"""

    def search(
        self,
        vector: Sequence[float],
        *,
        top_k: int = 5,
        where: Mapping[str, Any] | None = None,
    ) -> Tuple[VectorHit, ...]:
        """按余弦相似度降序返回最多 ``top_k`` 条。"""

    def delete(self, ids: Sequence[str]) -> int:
        """按 id 删除，返回实际删除条数（不存在的 id 不算）。"""

    def count(self) -> int:
        """当前条数。"""


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    """余弦相似度，范围 [-1, 1]。

    维度不一致抛 :class:`DimensionMismatchError`；零向量返回 0（而不是除零崩溃，
    也不是 1——「什么都没表示」与「完全相似」是两回事）。
    """
    if len(left) != len(right):
        raise DimensionMismatchError(len(left), len(right))
    dot = 0.0
    left_norm = 0.0
    right_norm = 0.0
    for a, b in zip(left, right):
        dot += a * b
        left_norm += a * a
        right_norm += b * b
    if left_norm <= 0.0 or right_norm <= 0.0:
        return 0.0
    return dot / (math.sqrt(left_norm) * math.sqrt(right_norm))
