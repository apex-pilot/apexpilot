"""内存向量库：暴力算余弦相似度。

用途明确，不冒充向量数据库：

- 单机 / 嵌入式形态（架构 §2 的 Embedded 验收形态）；
- 单元测试与 demo；
- 规模上限约「几万条 × 几百维」——超过这个量级请换 pgvector / Qdrant / Milvus，
  而不是给这个类加索引。给内存实现加 HNSW 是典型的「用错了工具还加了复杂度」。

暴力检索的好处是结果**完全可预测**：同样的输入必然得到同样的排序，测试可以直接
断言具体 id，不必容忍近似最近邻（ANN）带来的抖动。
"""

from __future__ import annotations

import threading
from typing import Any, Dict, Mapping, Sequence, Tuple

from ...kernel.vector import (
    DimensionMismatchError,
    VectorHit,
    VectorRecord,
    cosine_similarity,
)

__all__ = ("MemoryVectorStore",)


class MemoryVectorStore:
    """进程内向量库。

    维度在**第一次写入**时确定，之后所有写入与查询都必须一致。这比要求构造时显式
    传 ``dim`` 少一个必填参数，同时保留了「混用不同维度立刻失败」的保护——那正是
    换过嵌入模型却忘了重建索引时会发生的事。
    """

    __slots__ = ("_dim", "_items", "_lock")

    def __init__(self, *, dim: int | None = None) -> None:
        if dim is not None and dim <= 0:
            raise ValueError(f"dim 必须为正数，当前为 {dim!r}")
        self._dim = dim
        self._items: Dict[str, VectorRecord] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ 查询
    @property
    def dim(self) -> int | None:
        return self._dim

    def count(self) -> int:
        with self._lock:
            return len(self._items)

    def ids(self) -> Tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._items))

    def get(self, item_id: str) -> VectorRecord | None:
        with self._lock:
            return self._items.get(item_id)

    # ------------------------------------------------------------------ 写入
    def upsert(self, items: Sequence[VectorRecord]) -> int:
        if not items:
            return 0
        # 先整体校验再写入：中途失败会留下"写了一半"的库，比整批失败更难收拾
        for item in items:
            self._check_dim(len(item.vector))
        with self._lock:
            if self._dim is None:
                self._dim = len(items[0].vector)
            for item in items:
                self._items[item.id] = item
        return len(items)

    def delete(self, ids: Sequence[str]) -> int:
        removed = 0
        with self._lock:
            for item_id in ids:
                if self._items.pop(item_id, None) is not None:
                    removed += 1
        return removed

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            # dim 刻意不清：清空数据不等于换了嵌入模型。要换模型就新建一个 store。

    # ------------------------------------------------------------------ 检索
    def search(
        self,
        vector: Sequence[float],
        *,
        top_k: int = 5,
        where: Mapping[str, Any] | None = None,
    ) -> Tuple[VectorHit, ...]:
        if top_k <= 0:
            raise ValueError(f"top_k 必须为正数，当前为 {top_k!r}")
        if self._dim is not None:
            self._check_dim(len(vector))

        with self._lock:
            snapshot = list(self._items.values())

        scored: list[VectorHit] = []
        for record in snapshot:
            if where and not _matches(record.meta, where):
                continue
            scored.append(
                VectorHit(
                    id=record.id,
                    score=cosine_similarity(vector, record.vector),
                    meta=record.meta,
                )
            )
        # 分数相同则按 id 升序：结果必须是确定的，否则同样的查询两次可能不同，
        # 测试与排查都无从下手
        scored.sort(key=lambda hit: (-hit.score, hit.id))
        return tuple(scored[:top_k])

    # ------------------------------------------------------------------ 内部
    def _check_dim(self, actual: int) -> None:
        if self._dim is not None and actual != self._dim:
            raise DimensionMismatchError(self._dim, actual)
        if actual <= 0:
            raise DimensionMismatchError(self._dim or 0, actual)

    def __repr__(self) -> str:
        return f"MemoryVectorStore(dim={self._dim}, count={self.count()})"


def _matches(meta: Mapping[str, Any], where: Mapping[str, Any]) -> bool:
    """等值过滤。meta 里缺的 key 一律视为不匹配。"""
    for key, expected in where.items():
        if key not in meta or meta[key] != expected:
            return False
    return True

