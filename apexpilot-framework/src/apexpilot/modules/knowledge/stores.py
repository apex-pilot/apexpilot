"""块文本存储：向量库里只有 id 与向量，原文在这里。

**为什么原文不塞进向量库的 meta**：多数向量库的 meta 是给过滤用的附带信息，
不适合存大段文本（有的实现会限制大小、有的会拖慢检索）。而检索结果必须能取回
原文——所以向量库管「像不像」，这里管「是什么」，两边靠 chunk_id 对齐。
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Protocol, Sequence, Tuple, runtime_checkable

from ...kernel import RelationalStore
from .errors import MissingChunkError
from .models import Chunk

__all__ = ("ChunkStore", "DocSummary", "MemoryChunkStore", "SqlChunkStore")


@dataclass(frozen=True)
class DocSummary:
    """一份已入库文档的概况（面板与 stats 用）。"""

    doc_id: str
    chunks: int
    title: str = ""


@runtime_checkable
class ChunkStore(Protocol):
    """块文本存储。"""

    def save(self, chunks: Sequence[Chunk]) -> int: ...

    def get(self, chunk_id: str) -> Chunk | None: ...

    def list(self, doc_id: str) -> Tuple[Chunk, ...]: ...

    def delete_doc(self, doc_id: str) -> int: ...

    def count(self) -> int: ...

    def docs(self) -> Tuple[DocSummary, ...]: ...


def _dumps(meta: Mapping[str, Any], chunk_id: str) -> str:
    try:
        return json.dumps(dict(meta), ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        # 序列化失败立即报错，不静默 default=str：那会把日期/对象变成不可还原的
        # 字符串，等到检索时才发现溯源信息已经变形
        raise ValueError(f"块 {chunk_id!r} 的 meta 无法序列化为 JSON：{exc}") from exc


def _loads(text: str) -> Dict[str, Any]:
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


class MemoryChunkStore:
    """进程内实现。"""

    __slots__ = ("_by_doc", "_by_id", "_lock")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_id: Dict[str, Chunk] = {}
        self._by_doc: Dict[str, List[str]] = {}

    def save(self, chunks: Sequence[Chunk]) -> int:
        if not chunks:
            return 0
        with self._lock:
            for chunk in chunks:
                self._by_id[chunk.chunk_id] = chunk
                ids = self._by_doc.setdefault(chunk.doc_id, [])
                if chunk.chunk_id not in ids:
                    ids.append(chunk.chunk_id)
        return len(chunks)

    def get(self, chunk_id: str) -> Chunk | None:
        with self._lock:
            return self._by_id.get(chunk_id)

    def require(self, chunk_id: str) -> Chunk:
        found = self.get(chunk_id)
        if found is None:
            raise MissingChunkError(f"chunk {chunk_id!r} 不存在")
        return found

    def list(self, doc_id: str) -> Tuple[Chunk, ...]:
        with self._lock:
            ids = list(self._by_doc.get(doc_id, ()))
            chunks = [self._by_id[item] for item in ids if item in self._by_id]
        return tuple(sorted(chunks, key=lambda item: item.index))

    def delete_doc(self, doc_id: str) -> int:
        with self._lock:
            ids = self._by_doc.pop(doc_id, [])
            removed = 0
            for chunk_id in ids:
                if self._by_id.pop(chunk_id, None) is not None:
                    removed += 1
        return removed

    def count(self) -> int:
        with self._lock:
            return len(self._by_id)

    def docs(self) -> Tuple[DocSummary, ...]:
        with self._lock:
            snapshot = {doc_id: list(ids) for doc_id, ids in self._by_doc.items()}
            by_id = dict(self._by_id)
        summaries: list[DocSummary] = []
        for doc_id, ids in snapshot.items():
            title = ""
            for chunk_id in ids:
                chunk = by_id.get(chunk_id)
                if chunk is not None:
                    title = str(chunk.meta.get("title") or "")
                    break
            summaries.append(DocSummary(doc_id=doc_id, chunks=len(ids), title=title))
        return tuple(sorted(summaries, key=lambda item: item.doc_id))

    def clear(self) -> None:
        with self._lock:
            self._by_id.clear()
            self._by_doc.clear()


class SqlChunkStore:
    """关系库实现。只依赖 ``RelationalStore``，不 import 任何数据库驱动。"""

    def __init__(self, store: RelationalStore, *, table_prefix: str = "knowledge") -> None:
        if not isinstance(table_prefix, str) or not table_prefix.strip():
            raise ValueError(f"table_prefix 必须是非空字符串，当前为 {table_prefix!r}")
        self._store = store
        self._table = f"{table_prefix.strip()}_chunks"
        self._ensure_schema()

    @property
    def table(self) -> str:
        return self._table

    def _ensure_schema(self) -> None:
        self._store.execute(
            f"CREATE TABLE IF NOT EXISTS {self._table} ("
            " chunk_id TEXT PRIMARY KEY,"
            " doc_id TEXT NOT NULL,"
            " idx INTEGER NOT NULL,"
            " text TEXT NOT NULL,"
            " meta TEXT NOT NULL"
            ")"
        )
        # 按 doc_id 查原文、按 doc_id 删整篇都走这条索引
        self._store.execute(
            f"CREATE INDEX IF NOT EXISTS {self._table}_doc_idx"
            f" ON {self._table} (doc_id, idx)"
        )

    def save(self, chunks: Sequence[Chunk]) -> int:
        if not chunks:
            return 0
        with self._store.transaction():
            for chunk in chunks:
                self._store.execute(
                    f"INSERT INTO {self._table} (chunk_id, doc_id, idx, text, meta)"
                    " VALUES (?, ?, ?, ?, ?)"
                    " ON CONFLICT (chunk_id) DO UPDATE SET"
                    " doc_id = excluded.doc_id, idx = excluded.idx,"
                    " text = excluded.text, meta = excluded.meta",
                    (
                        chunk.chunk_id,
                        chunk.doc_id,
                        chunk.index,
                        chunk.text,
                        _dumps(chunk.meta, chunk.chunk_id),
                    ),
                )
        return len(chunks)

    def get(self, chunk_id: str) -> Chunk | None:
        rows = self._store.query(
            f"SELECT * FROM {self._table} WHERE chunk_id = ?", (chunk_id,)
        )
        return _row_to_chunk(rows[0]) if rows else None

    def require(self, chunk_id: str) -> Chunk:
        found = self.get(chunk_id)
        if found is None:
            raise MissingChunkError(f"chunk {chunk_id!r} 不存在")
        return found

    def list(self, doc_id: str) -> Tuple[Chunk, ...]:
        rows = self._store.query(
            f"SELECT * FROM {self._table} WHERE doc_id = ? ORDER BY idx", (doc_id,)
        )
        return tuple(_row_to_chunk(row) for row in rows)

    def delete_doc(self, doc_id: str) -> int:
        return self._store.execute(f"DELETE FROM {self._table} WHERE doc_id = ?", (doc_id,))

    def count(self) -> int:
        rows = self._store.query(f"SELECT COUNT(*) AS total FROM {self._table}")
        return int(rows[0]["total"]) if rows else 0

    def docs(self) -> Tuple[DocSummary, ...]:
        rows = self._store.query(
            f"SELECT doc_id, COUNT(*) AS total, MIN(meta) AS meta"
            f" FROM {self._table} GROUP BY doc_id ORDER BY doc_id"
        )
        summaries = []
        for row in rows:
            meta = _loads(str(row["meta"] or "{}"))
            summaries.append(
                DocSummary(
                    doc_id=str(row["doc_id"]),
                    chunks=int(row["total"]),
                    title=str(meta.get("title") or ""),
                )
            )
        return tuple(summaries)

    def clear(self) -> None:
        self._store.execute(f"DELETE FROM {self._table}")


def _row_to_chunk(row: Mapping[str, Any]) -> Chunk:
    return Chunk(
        chunk_id=str(row["chunk_id"]),
        doc_id=str(row["doc_id"]),
        index=int(row["idx"]),
        text=str(row["text"]),
        meta=_loads(str(row["meta"] or "{}")),
    )
