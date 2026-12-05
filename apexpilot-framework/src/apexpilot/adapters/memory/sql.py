"""关系库记忆存储。

只依赖 ``kernel.RelationalStore`` 的三个动作（``execute`` / ``query`` /
``transaction``），不 import 任何数据库驱动——与 ``SqlCheckpointStore`` 同一口径。
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Mapping, Tuple

from ...kernel.memory import (
    MemoryEntry,
    MemoryInvalidError,
    MemoryScope,
    StaleMemoryError,
)
from ...kernel.storage import RelationalStore

__all__ = ("SqlMemoryStore",)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _dump(value: Any, what: str) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise MemoryInvalidError(f"{what} 无法序列化为 JSON：{exc}") from exc


def _load(raw: Any) -> Any:
    if raw is None:
        return None
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    return json.loads(raw)


def _parse_time(raw: Any) -> datetime:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    parsed = datetime.fromisoformat(str(raw))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


class SqlMemoryStore:
    """一张表装全部记忆，主键是 ``(scope_type, scope_id, kind, mem_key)``。

    **关于列名**：``mem_key`` 而不是 ``key``，``value_json`` / ``meta_json`` 而
    不是 ``value`` / ``meta``——避开各家数据库的关键字与类型名（``KEY`` 在 MySQL
    是保留字，``text`` 在多数库里是类型名）。这类坑只在换后端时才炸，提前避掉
    比事后加引号省事。

    **关于 upsert**：用 ``ON CONFLICT ... DO UPDATE`` 而不是 ``INSERT OR
    REPLACE``——后者是 SQLite 扩展语法，换 Postgres 就要改实现。
    """

    def __init__(self, store: RelationalStore, *, table_prefix: str = "apexpilot") -> None:
        if not isinstance(table_prefix, str) or not table_prefix.strip():
            raise ValueError(f"table_prefix 必须是非空字符串，当前为 {table_prefix!r}")
        self._store = store
        self._table = f"{table_prefix.strip()}_memory"
        self._ensure_schema()

    @property
    def table(self) -> str:
        return self._table

    def _ensure_schema(self) -> None:
        self._store.execute(
            f"CREATE TABLE IF NOT EXISTS {self._table} ("
            " scope_type TEXT NOT NULL,"
            " scope_id TEXT NOT NULL,"
            " kind TEXT NOT NULL,"
            " mem_key TEXT NOT NULL,"
            " value_json TEXT NOT NULL,"
            " text TEXT,"
            " meta_json TEXT NOT NULL,"
            " version INTEGER NOT NULL,"
            " created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL,"
            " PRIMARY KEY (scope_type, scope_id, kind, mem_key)"
            ")"
        )

    # ------------------------------------------------------------------ 写入
    def put(self, entry: MemoryEntry, *, expected_version: int | None = None) -> MemoryEntry:
        now = _now()
        if expected_version is not None:
            return self._put_locked(entry, expected_version, now)
        return self._put_unconditional(entry, now)

    def _put_locked(self, entry: MemoryEntry, expected: int, now: datetime) -> MemoryEntry:
        stored = replace(entry, version=expected + 1, updated_at=now)
        affected = self._store.execute(
            f"UPDATE {self._table}"
            " SET value_json = ?, text = ?, meta_json = ?, version = ?, updated_at = ?"
            " WHERE scope_type = ? AND scope_id = ? AND kind = ? AND mem_key = ?"
            " AND version = ?",
            (
                _dump(entry.value, "value"),
                entry.text,
                _dump(dict(entry.meta), "meta"),
                stored.version,
                now.isoformat(),
                entry.scope.type,
                entry.scope.id,
                entry.kind,
                entry.key,
                expected,
            ),
        )
        if affected == 0:
            # 可能是「条目不存在」也可能是「版本不符」，两者都要给出实际版本
            current = self.get(entry.scope, entry.kind, entry.key)
            raise StaleMemoryError(expected, current.version if current is not None else 0)
        if current := self.get(entry.scope, entry.kind, entry.key):
            return current
        return stored

    def _put_unconditional(self, entry: MemoryEntry, now: datetime) -> MemoryEntry:
        existing = self.get(entry.scope, entry.kind, entry.key)
        version = (existing.version if existing is not None else 0) + 1
        created = existing.created_at if existing is not None else now
        stored = replace(entry, version=version, created_at=created, updated_at=now)
        self._store.execute(
            f"INSERT INTO {self._table}"
            " (scope_type, scope_id, kind, mem_key, value_json, text, meta_json,"
            "  version, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (scope_type, scope_id, kind, mem_key) DO UPDATE SET"
            "  value_json = excluded.value_json,"
            "  text = excluded.text,"
            "  meta_json = excluded.meta_json,"
            "  version = excluded.version,"
            "  updated_at = excluded.updated_at",
            (
                stored.scope.type,
                stored.scope.id,
                stored.kind,
                stored.key,
                _dump(stored.value, "value"),
                stored.text,
                _dump(dict(stored.meta), "meta"),
                stored.version,
                created.isoformat(),
                now.isoformat(),
            ),
        )
        return stored

    def delete(self, scope: MemoryScope, kind: str, key: str) -> bool:
        affected = self._store.execute(
            f"DELETE FROM {self._table}"
            " WHERE scope_type = ? AND scope_id = ? AND kind = ? AND mem_key = ?",
            (scope.type, scope.id, kind, key),
        )
        return affected > 0

    # ------------------------------------------------------------------ 查询
    def get(self, scope: MemoryScope, kind: str, key: str) -> MemoryEntry | None:
        rows = self._store.query(
            f"SELECT * FROM {self._table}"
            " WHERE scope_type = ? AND scope_id = ? AND kind = ? AND mem_key = ?",
            (scope.type, scope.id, kind, key),
        )
        return _row_to_entry(rows[0]) if rows else None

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
        sql = (
            f"SELECT * FROM {self._table}"
            " WHERE scope_type = ? AND scope_id = ?"
        )
        params: list[Any] = [scope.type, scope.id]
        if kind is not None:
            sql += " AND kind = ?"
            params.append(kind)
        if prefix is not None:
            # 不用 LIKE：前缀里的 % 和 _ 会被当成通配符，得额外转义才安全
            sql += " AND substr(mem_key, 1, ?) = ?"
            params.extend([len(prefix), prefix])
        sql += " ORDER BY updated_at DESC, kind ASC, mem_key ASC LIMIT ?"
        params.append(limit)
        return tuple(_row_to_entry(row) for row in self._store.query(sql, tuple(params)))

    # ------------------------------------------------------------------ 辅助
    def count(self, scope: MemoryScope | None = None) -> int:
        if scope is None:
            rows = self._store.query(f"SELECT COUNT(*) AS n FROM {self._table}")
        else:
            rows = self._store.query(
                f"SELECT COUNT(*) AS n FROM {self._table}"
                " WHERE scope_type = ? AND scope_id = ?",
                (scope.type, scope.id),
            )
        return int(rows[0]["n"]) if rows else 0

    def __repr__(self) -> str:
        return f"SqlMemoryStore(table={self._table!r}, count={self.count()})"


def _row_to_entry(row: Mapping[str, Any]) -> MemoryEntry:
    return MemoryEntry(
        scope=MemoryScope(str(row["scope_type"]), str(row["scope_id"])),
        kind=str(row["kind"]),
        key=str(row["mem_key"]),
        value=_load(row["value_json"]),
        text=None if row["text"] is None else str(row["text"]),
        meta=_load(row["meta_json"]) or {},
        version=int(row["version"]),
        created_at=_parse_time(row["created_at"]),
        updated_at=_parse_time(row["updated_at"]),
    )
