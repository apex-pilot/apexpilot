"""进程内记忆存储：一个字典。

用途与 ``MemoryVectorStore`` 一致——单机形态、单元测试、demo。不冒充持久化：
进程退出就没了，需要跨重启请用 ``SqlMemoryStore`` 或宿主自己的实现。
"""

from __future__ import annotations

import threading
from dataclasses import replace
from datetime import datetime, timezone
from typing import Dict, Tuple

from ...kernel.memory import (
    MemoryEntry,
    MemoryScope,
    StaleMemoryError,
)

__all__ = ("InMemoryStore",)

_PK = Tuple[str, str, str, str]


def _pk(scope: MemoryScope, kind: str, key: str) -> _PK:
    return (scope.type, scope.id, kind, key)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class InMemoryStore:
    """进程内实现。

    写入语义与 ``SqlMemoryStore`` 完全一致（同一组测试跑两遍）：同主键覆盖、
    ``version`` 单调递增、``created_at`` 保留首次写入时间。
    """

    __slots__ = ("_items", "_lock")

    def __init__(self) -> None:
        self._items: Dict[_PK, MemoryEntry] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ 写入
    def put(self, entry: MemoryEntry, *, expected_version: int | None = None) -> MemoryEntry:
        pk = _pk(entry.scope, entry.kind, entry.key)
        now = _now()
        with self._lock:
            old = self._items.get(pk)
            actual = old.version if old is not None else 0
            if expected_version is not None and expected_version != actual:
                raise StaleMemoryError(expected_version, actual)
            stored = replace(
                entry,
                version=actual + 1,
                created_at=old.created_at if old is not None else now,
                updated_at=now,
            )
            self._items[pk] = stored
        return stored

    def delete(self, scope: MemoryScope, kind: str, key: str) -> bool:
        with self._lock:
            return self._items.pop(_pk(scope, kind, key), None) is not None

    # ------------------------------------------------------------------ 查询
    def get(self, scope: MemoryScope, kind: str, key: str) -> MemoryEntry | None:
        with self._lock:
            return self._items.get(_pk(scope, kind, key))

    def list(
        self,
        scope: MemoryScope,
        *,
        kind: str | None = None,
        limit: int = 100,
        prefix: str | None = None,
    ) -> Tuple[MemoryEntry, ...]:
        if limit <= 0:
            raise ValueError(f"limit 必须为正数，当前为 {limit!r}")
        with self._lock:
            snapshot = list(self._items.values())

        hits = [
            item
            for item in snapshot
            if item.scope == scope
            and (kind is None or item.kind == kind)
            and (prefix is None or item.key.startswith(prefix))
        ]
        # 分数相同按 key 升序：结果必须确定，否则同样的查询两次可能不同，
        # 测试与排查都无从下手
        hits.sort(key=lambda item: (-item.updated_at.timestamp(), item.kind, item.key))
        return tuple(hits[:limit])

    # ------------------------------------------------------------------ 辅助
    def count(self, scope: MemoryScope | None = None) -> int:
        with self._lock:
            if scope is None:
                return len(self._items)
            return sum(1 for item in self._items.values() if item.scope == scope)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def __repr__(self) -> str:
        return f"InMemoryStore(count={self.count()})"
