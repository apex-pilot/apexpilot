"""DB-API 版共享实现（Q-22，extras：``apexpilot[postgres]`` / ``apexpilot[mysql]``）。

三次尝试证明「只认协议」是对的：

- SDK 内部所有 SQL 一律用 **qmark（``?``）** 写，适配器负责改写成目标驱动的占位符；
  这样 ``SqlCheckpointStore`` / ``SqlInterruptStore`` 这类已有实现换库不用动一行。
- 事务是**嵌套即复用**：``transaction()`` 可以套用，只有最外层提交/回滚。
- 行一律转成 ``dict``（不依赖 ``sqlite3.Row`` 之类的驱动特性），换库不改上层。

三条硬约束（与 Redis 版一致）：

1. import 不碰第三方驱动；:func:`connect_postgres` / :func:`connect_mysql` 才惰性 import。
2. 表名带前缀，一个库可按「app 实例即租户」分表。
3. 连不上就报错，**不静默回退内存实现**。
"""

from __future__ import annotations

import json
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Mapping, Optional, Protocol, Sequence

from ..kernel.chat import (
    ChatInvalidError,
    ChatMessage,
    ChatScope,
    Conversation,
    ConversationNotFoundError,
    _check_limit,
)
from ..kernel.storage import StorageNotConfiguredError

__all__ = (
    "SqlUnavailableError",
    "ConnectionFactory",
    "SqlRelationalStore",
    "SqlChatStore",
    "connect_sqlite",
    "connect_postgres",
    "connect_mysql",
)


class SqlUnavailableError(StorageNotConfiguredError):
    """关系库不可用。**不要**捕获它去降级到内存实现（多副本下混算比报错更糟）。"""


class ConnectionFactory(Protocol):
    """``() -> DB-API 2.0 Connection``。宿主决定连接串、池化与超时。"""

    def __call__(self) -> Any: ...


#: 支持的占位符风格。SDK 内部 SQL 用 qmark，这里只负责改写。
_PARAMSTYLES = {"qmark": "?", "format": "%s", "pyformat": "%s", "numeric": ":1"}


@dataclass(frozen=True)
class _Depth:
    value: int = 0


class SqlRelationalStore:
    """``kernel.RelationalStore`` 的 DB-API 实现。

    一个实例持有一条连接（用锁串行化）。多副本部署时每个进程一条，
    并发靠数据库自身；需要连接池请在 :class:`ConnectionFactory` 里做。
    """

    __slots__ = ("_factory", "_paramstyle", "_lock", "_conn", "_depth", "_closed")

    def __init__(self, factory: ConnectionFactory, *, paramstyle: str = "qmark") -> None:
        if paramstyle not in _PARAMSTYLES:
            raise ValueError(f"paramstyle 必须是 {sorted(_PARAMSTYLES)}，当前 {paramstyle!r}")
        if not callable(factory):
            raise TypeError("factory 必须可调用：() -> DB-API Connection")
        self._factory = factory
        self._paramstyle = paramstyle
        self._lock = threading.RLock()
        self._conn: Any = None
        self._depth = 0
        self._closed = False

    # ------------------------------------------------------------------ 连接
    def _connection(self) -> Any:
        if self._closed:
            raise SqlUnavailableError("连接已关闭：这个 store 不能再用了")
        if self._conn is None:
            self._conn = self._factory()
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None
            self._closed = True

    def unavailable(self) -> bool:
        """健康检查用：能不能拿到连接。**不抛异常**，只回答是与否。"""
        try:
            self._connection()
        except Exception:  # noqa: BLE001 - 健康检查不该抛
            return True
        return False

    # ------------------------------------------------------------------ SQL
    def _sql(self, sql: str) -> str:
        if self._paramstyle == "qmark":
            return sql
        return sql.replace("?", _PARAMSTYLES[self._paramstyle])

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self._lock:
            conn = self._connection()
            cursor = conn.cursor()
            try:
                cursor.execute(self._sql(sql), tuple(params))
                affected = int(getattr(cursor, "rowcount", 0) or 0)
                if self._depth == 0:
                    conn.commit()
                return affected
            except Exception:
                if self._depth == 0:
                    conn.rollback()
                raise
            finally:
                cursor.close()

    def query(self, sql: str, params: Sequence[Any] = ()) -> Sequence[Mapping[str, Any]]:
        with self._lock:
            conn = self._connection()
            cursor = conn.cursor()
            try:
                cursor.execute(self._sql(sql), tuple(params))
                rows = cursor.fetchall() or ()
                columns = [column[0] for column in (cursor.description or ())]
                return tuple(dict(zip(columns, row)) for row in rows)
            finally:
                cursor.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """嵌套即复用：只有最外层提交/回滚。"""
        with self._lock:
            conn = self._connection()
            outermost = self._depth == 0
            self._depth += 1
            try:
                yield
            except BaseException:
                self._depth -= 1
                if outermost:
                    conn.rollback()
                raise
            else:
                self._depth -= 1
                if outermost:
                    conn.commit()


class SqlChatStore:
    """``kernel.ChatStore`` 的关系库实现。

    ``seq`` 由**事务内** ``seq + 1`` 分配：不用 ``max(seq)+1``（并发下会撞），
    也不用数据库自增（跨会话会串号）。
    """

    __slots__ = ("_store", "_conversations", "_messages")

    def __init__(self, store: SqlRelationalStore, *, table_prefix: str = "kernel") -> None:
        if not isinstance(table_prefix, str) or not table_prefix.strip():
            raise ValueError(f"table_prefix 必须是非空字符串，当前 {table_prefix!r}")
        self._store = store
        prefix = table_prefix.strip()
        self._conversations = f"{prefix}_conversations"
        self._messages = f"{prefix}_messages"
        self._ensure_schema()

    @property
    def conversations_table(self) -> str:
        return self._conversations

    @property
    def messages_table(self) -> str:
        return self._messages

    def _ensure_schema(self) -> None:
        self._store.execute(
            f"CREATE TABLE IF NOT EXISTS {self._conversations} ("
            " id TEXT PRIMARY KEY,"
            " tenant_id TEXT NOT NULL,"
            " owner_id TEXT NOT NULL,"
            " title TEXT NOT NULL DEFAULT '',"
            " created_at TEXT NOT NULL,"
            " seq INTEGER NOT NULL DEFAULT 0"
            ")"
        )
        self._store.execute(
            f"CREATE TABLE IF NOT EXISTS {self._messages} ("
            " conversation_id TEXT NOT NULL,"
            " seq INTEGER NOT NULL,"
            " role TEXT NOT NULL,"
            " text TEXT NOT NULL,"
            " payload TEXT NOT NULL,"
            " created_at TEXT NOT NULL,"
            " PRIMARY KEY (conversation_id, seq)"
            ")"
        )

    # ------------------------------------------------------------------ 会话
    def _conversation(self, row: Mapping[str, Any]) -> Conversation:
        return Conversation(
            id=str(row["id"]),
            scope=ChatScope(str(row["tenant_id"]), str(row["owner_id"])),
            created_at=str(row["created_at"]),
            title=str(row["title"] or ""),
            seq=int(row["seq"] or 0),
        )

    def create(
        self,
        scope: ChatScope,
        *,
        title: str = "",
        conversation_id: Optional[str] = None,
    ) -> Conversation:
        cid = conversation_id or uuid.uuid4().hex
        existing = self.get(scope, cid)
        if existing is not None:
            raise ChatInvalidError(f"会话 {cid!r} 已存在（不静默覆盖：那会抹掉别人的历史）")
        created_at = _utc_now()
        with self._store.transaction():
            self._store.execute(
                f"INSERT INTO {self._conversations}"
                " (id, tenant_id, owner_id, title, created_at, seq) VALUES (?, ?, ?, ?, ?, 0)",
                (cid, scope.tenant_id, scope.owner_id, title, created_at),
            )
        return Conversation(id=cid, scope=scope, created_at=created_at, title=title, seq=0)

    def get(self, scope: ChatScope, conversation_id: str) -> Optional[Conversation]:
        rows = self._store.query(
            f"SELECT * FROM {self._conversations}"
            " WHERE id = ? AND tenant_id = ? AND owner_id = ?",
            (conversation_id, scope.tenant_id, scope.owner_id),
        )
        return self._conversation(rows[0]) if rows else None

    def list(self, scope: ChatScope, *, limit: int = 20) -> tuple[Conversation, ...]:
        _check_limit(limit)
        rows = self._store.query(
            f"SELECT * FROM {self._conversations}"
            " WHERE tenant_id = ? AND owner_id = ?"
            " ORDER BY created_at DESC, id DESC LIMIT ?",
            (scope.tenant_id, scope.owner_id, limit),
        )
        return tuple(self._conversation(row) for row in rows)

    # ------------------------------------------------------------------ 消息
    def append(
        self,
        scope: ChatScope,
        conversation_id: str,
        *,
        role: str,
        text: str,
        payload: Mapping[str, Any],
    ) -> ChatMessage:
        if not isinstance(role, str) or not role.strip():
            raise ChatInvalidError("role 必须是非空字符串")
        created_at = _utc_now()
        with self._store.transaction():
            rows = self._store.query(
                f"SELECT seq FROM {self._conversations}"
                " WHERE id = ? AND tenant_id = ? AND owner_id = ?",
                (conversation_id, scope.tenant_id, scope.owner_id),
            )
            if not rows:
                raise ConversationNotFoundError(
                    f"会话 {conversation_id!r} 不存在或不属于该 scope"
                )
            seq = int(rows[0]["seq"] or 0) + 1
            self._store.execute(
                f"UPDATE {self._conversations} SET seq = ? WHERE id = ?",
                (seq, conversation_id),
            )
            self._store.execute(
                f"INSERT INTO {self._messages}"
                " (conversation_id, seq, role, text, payload, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    conversation_id,
                    seq,
                    role,
                    text,
                    json.dumps(dict(payload), ensure_ascii=False, default=str),
                    created_at,
                ),
            )
        return ChatMessage(
            seq=seq, role=role, text=text, payload=dict(payload), created_at=created_at
        )

    def page(
        self,
        scope: ChatScope,
        conversation_id: str,
        *,
        after_seq: int = 0,
        limit: int = 20,
    ) -> tuple[ChatMessage, ...]:
        _check_limit(limit)
        if self.get(scope, conversation_id) is None:
            raise ConversationNotFoundError(
                f"会话 {conversation_id!r} 不存在或不属于该 scope"
            )
        rows = self._store.query(
            f"SELECT * FROM {self._messages}"
            " WHERE conversation_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
            (conversation_id, after_seq, limit),
        )
        return tuple(
            ChatMessage(
                seq=int(row["seq"]),
                role=str(row["role"]),
                text=str(row["text"]),
                payload=json.loads(row["payload"]),
                created_at=str(row["created_at"]),
            )
            for row in rows
        )


def _utc_now() -> str:
    from ..agentkit.checkpoint.models import utc_now

    return utc_now()


# ------------------------------------------------------------------ 连接工厂
def connect_sqlite(path: str = ":memory:") -> Callable[[], Any]:
    """标准库 sqlite3。**只在单进程内可用**，多副本请换 Postgres/MySQL。"""
    import sqlite3

    def factory() -> Any:
        conn = sqlite3.connect(path, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    return factory


def connect_postgres(dsn: str, **kwargs: Any) -> Callable[[], Any]:
    """psycopg 3（extras：``apexpilot[postgres]``）。占位符是 ``%s``。"""
    try:
        import psycopg  # noqa: PLC0415 - 延迟导入，保证未装 extras 时 import 本模块不炸
    except ModuleNotFoundError as exc:
        raise SqlUnavailableError(
            "缺少 postgres 驱动：pip install 'apexpilot-framework[postgres]'"
        ) from exc
    if not dsn:
        raise SqlUnavailableError("Postgres dsn 不能为空")
    return lambda: psycopg.connect(dsn, **kwargs)


def connect_mysql(dsn_kwargs: Mapping[str, Any]) -> Callable[[], Any]:
    """PyMySQL（extras：``apexpilot[mysql]``）。占位符是 ``%s``。"""
    try:
        import pymysql  # noqa: PLC0415 - 延迟导入
    except ModuleNotFoundError as exc:
        raise SqlUnavailableError(
            "缺少 mysql 驱动：pip install 'apexpilot-framework[mysql]'"
        ) from exc
    return lambda: pymysql.connect(**dict(dsn_kwargs))
