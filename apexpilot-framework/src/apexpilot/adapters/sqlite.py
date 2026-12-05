"""SQLite 参考实现：``ChatStore`` 与 ``TaskStore`` 的持久版。

为什么放在 ``adapters`` 而不是 ``kernel`` / ``gateway``
------------------------------------------------------
存储选型是宿主的决定（内存 / SQLite / PostgreSQL / 对象存储各有场合），SDK 只给协议。
把具体实现塞进 ``kernel`` 会让「内核零第三方依赖 + 只定义契约」这条边界变模糊；
``sqlite3`` 又是标准库，放 ``adapters`` 刚好——它是「可替换实现」该待的地方。

它是**参考实现，不是推荐的生产方案**：单文件 + 单写锁，够中小规模、够证明「重启不丢」。
高并发写入请换真正的数据库——协议只有几个方法，换掉不影响业务代码。

为什么这些坑只有写持久版才会暴露
--------------------------------
内存版里 ``seq`` 是「读一下、加一、写回去」，中间没有其他写入者能插进来，所以永远对。
换成持久化之后，两件事立刻成为真问题：

1. **seq 必须与插入在同一条写事务里分配**。先读后写、中间让出，两个并发追加就会拿到
   同一个 seq（或后写的覆盖先写的）。这里用 ``BEGIN IMMEDIATE`` 直接拿写锁。
2. **越权与不存在必须仍然不可区分**。SQL 里按 ``(id, tenant_id, owner_id)`` 一起匹配，
   查不到就返回 ``None`` / 抛同一个错误——不能先查 id 再比对归属，那样错误信息会泄
   露「这个会话确实存在」。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any, Mapping

from ..gateway.a2a.models import Task
from ..kernel.chat import (
    DEFAULT_PAGE_SIZE,
    MESSAGE_ROLES,
    ChatInvalidError,
    ChatMessage,
    ChatScope,
    Conversation,
    ConversationNotFoundError,
    _check_limit,
    _deep_copy,
    _now,
)

__all__ = ("SqliteChatStore", "SqliteTaskStore")

_CONVERSATIONS_DDL = """
CREATE TABLE IF NOT EXISTS conversations (
    id          TEXT PRIMARY KEY,
    tenant_id   TEXT NOT NULL,
    owner_id    TEXT NOT NULL,
    title       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    seq         INTEGER NOT NULL DEFAULT 0
)
"""

# 列顺序即「同一 scope 内新的在前」的排序依据：created_at 相同（同秒创建）时用 id 兜底，
# 保证翻页结果稳定——不稳定排序会让同一页出现两次或漏掉。
_CONVERSATIONS_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_conversations_scope
    ON conversations(tenant_id, owner_id, created_at DESC, id DESC)
"""

_MESSAGES_DDL = """
CREATE TABLE IF NOT EXISTS messages (
    conversation_id TEXT    NOT NULL,
    seq             INTEGER NOT NULL,
    role            TEXT    NOT NULL,
    text            TEXT    NOT NULL,
    payload         TEXT    NOT NULL,
    created_at      TEXT    NOT NULL,
    PRIMARY KEY (conversation_id, seq)
)
"""

_TASKS_DDL = """
CREATE TABLE IF NOT EXISTS a2a_tasks (
    id          TEXT PRIMARY KEY,
    context_id  TEXT NOT NULL,
    state       TEXT NOT NULL,
    payload     TEXT NOT NULL,
    updated_at  TEXT NOT NULL
)
"""

_TASKS_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_a2a_tasks_context ON a2a_tasks(context_id, id)
"""


def _connect(path: str) -> sqlite3.Connection:
    """打开连接并建表。``isolation_level=None`` = 关掉隐式事务，改由调用方显式 BEGIN。

    关掉隐式事务的理由：需要 ``BEGIN IMMEDIATE``（立刻拿写锁）。默认的 DEFERRED 会在
    读之后升级锁，两个并发写者在升级时可能撞 ``SQLITE_BUSY``，而那时已经读过了——
    重试逻辑变得难写。显式 BEGIN IMMEDIATE 让「拿不到锁」发生在事务开头。
    """
    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")  # 读写可并发：读不会被写阻塞
    conn.execute("PRAGMA foreign_keys=ON")
    for ddl in (
        _CONVERSATIONS_DDL,
        _CONVERSATIONS_INDEX_DDL,
        _MESSAGES_DDL,
        _TASKS_DDL,
        _TASKS_INDEX_DDL,
    ):
        conn.execute(ddl)
    return conn


class _Transaction:
    """``BEGIN IMMEDIATE`` / ``COMMIT`` / ``ROLLBACK`` 的最小包装。

    不用 ``with conn``：那走的是隐式事务（DEFERRED），拿不到「立刻占写锁」的语义。
    """

    __slots__ = ("_conn",)

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def __enter__(self) -> sqlite3.Connection:
        self._conn.execute("BEGIN IMMEDIATE")
        return self._conn

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc_type is None:
            self._conn.execute("COMMIT")
        else:
            self._conn.execute("ROLLBACK")


class SqliteChatStore:
    """``ChatStore`` 的 SQLite 实现。只 INSERT 不 UPDATE 消息——历史是证据。"""

    __slots__ = ("_conn", "_lock")

    def __init__(self, path: str) -> None:
        self._conn = _connect(path)
        # 连接跨线程共享（check_same_thread=False），所以写入必须串行化：
        # 事务边界在 SQL 层，锁只保护「拿连接」这一段。
        self._lock = threading.Lock()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ 会话
    def create(
        self,
        scope: ChatScope,
        *,
        title: str = "",
        conversation_id: str | None = None,
    ) -> Conversation:
        import uuid

        conversation_id = conversation_id or f"conv-{uuid.uuid4().hex[:16]}"
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise ChatInvalidError("conversation_id 必须是非空字符串")
        conversation = Conversation(
            id=conversation_id, scope=scope, created_at=_now(), title=title
        )
        with self._lock, _Transaction(self._conn) as conn:
            exists = conn.execute(
                "SELECT 1 FROM conversations WHERE id=?", (conversation_id,)
            ).fetchone()
            if exists is not None:
                # 跨 scope 撞 id 也拒绝：覆盖等于把别人的历史抹掉
                raise ChatInvalidError(
                    f"会话 {conversation_id} 已存在；显式指定 id 时不允许覆盖已有历史"
                )
            conn.execute(
                "INSERT INTO conversations(id, tenant_id, owner_id, title, created_at, seq)"
                " VALUES(?,?,?,?,?,0)",
                (
                    conversation_id,
                    scope.tenant_id,
                    scope.owner_id,
                    title,
                    conversation.created_at,
                ),
            )
        return conversation

    def get(self, scope: ChatScope, conversation_id: str) -> Conversation | None:
        # scope 进 WHERE：查不到既有「不存在」也有「不是你的」，调用方无从区分
        with self._lock:
            row = self._conn.execute(
                "SELECT id, tenant_id, owner_id, title, created_at, seq FROM conversations"
                " WHERE id=? AND tenant_id=? AND owner_id=?",
                (conversation_id, scope.tenant_id, scope.owner_id),
            ).fetchone()
        return None if row is None else _row_to_conversation(row)

    def list(
        self, scope: ChatScope, *, limit: int = DEFAULT_PAGE_SIZE
    ) -> tuple[Conversation, ...]:
        _check_limit(limit)
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, tenant_id, owner_id, title, created_at, seq FROM conversations"
                " WHERE tenant_id=? AND owner_id=?"
                " ORDER BY created_at DESC, id DESC LIMIT ?",
                (scope.tenant_id, scope.owner_id, limit),
            ).fetchall()
        return tuple(_row_to_conversation(row) for row in rows)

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
        if role not in MESSAGE_ROLES:
            raise ChatInvalidError(f"未知的消息角色 {role!r}（允许：{list(MESSAGE_ROLES)}）")
        if not isinstance(payload, Mapping):
            raise ChatInvalidError("payload 必须是 Mapping（调用方给 Message.to_dict()）")
        # 先做深拷贝 + 可序列化校验：写库失败前就把「不可序列化的东西」挡在业务层
        copied = _deep_copy(payload)
        created_at = _now()
        with self._lock, _Transaction(self._conn) as conn:
            row = conn.execute(
                "SELECT seq FROM conversations WHERE id=? AND tenant_id=? AND owner_id=?",
                (conversation_id, scope.tenant_id, scope.owner_id),
            ).fetchone()
            if row is None:
                raise ConversationNotFoundError(f"会话 {conversation_id} 不存在")
            seq = int(row[0]) + 1
            message = ChatMessage(
                seq=seq, role=role, text=text, payload=copied, created_at=created_at
            )
            conn.execute(
                "INSERT INTO messages(conversation_id, seq, role, text, payload, created_at)"
                " VALUES(?,?,?,?,?,?)",
                (
                    conversation_id,
                    seq,
                    role,
                    text,
                    json.dumps(copied, ensure_ascii=False),
                    created_at,
                ),
            )
            conn.execute("UPDATE conversations SET seq=? WHERE id=?", (seq, conversation_id))
        return message

    def page(
        self,
        scope: ChatScope,
        conversation_id: str,
        *,
        after_seq: int = 0,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> tuple[ChatMessage, ...]:
        _check_limit(limit)
        if not isinstance(after_seq, int) or isinstance(after_seq, bool) or after_seq < 0:
            raise ChatInvalidError(f"after_seq 必须是 >= 0 的整数，当前 {after_seq!r}")
        with self._lock:
            # 归属校验不能省：直接按 conversation_id 查会把别人的消息翻出来
            owned = self._conn.execute(
                "SELECT 1 FROM conversations WHERE id=? AND tenant_id=? AND owner_id=?",
                (conversation_id, scope.tenant_id, scope.owner_id),
            ).fetchone()
            if owned is None:
                raise ConversationNotFoundError(f"会话 {conversation_id} 不存在")
            rows = self._conn.execute(
                "SELECT seq, role, text, payload, created_at FROM messages"
                " WHERE conversation_id=? AND seq>? ORDER BY seq LIMIT ?",
                (conversation_id, after_seq, limit),
            ).fetchall()
        return tuple(_row_to_message(row) for row in rows)

    def __len__(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0])


class SqliteTaskStore:
    """``TaskStore`` 的 SQLite 实现。

    与 ``MemoryTaskStore`` 的差别只有一条，但那一条决定了 A2A 能不能用：客户端拿到
    ``task_id`` 之后可能隔很久才来 ``tasks/get``，内存实现撑不过重启。
    """

    __slots__ = ("_conn", "_lock")

    def __init__(self, path: str) -> None:
        self._conn = _connect(path)
        self._lock = threading.Lock()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def put(self, task: Task) -> None:
        payload = json.dumps(task.to_dict(), ensure_ascii=False)
        with self._lock, _Transaction(self._conn) as conn:
            # 同一个 id 会被反复写（状态推进），所以是 REPLACE 而不是 INSERT
            conn.execute(
                "INSERT OR REPLACE INTO a2a_tasks(id, context_id, state, payload, updated_at)"
                " VALUES(?,?,?,?,?)",
                (task.id, task.context_id, task.state.value, payload, _now()),
            )

    def get(self, task_id: str) -> Task | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM a2a_tasks WHERE id=?", (task_id,)
            ).fetchone()
        return None if row is None else Task.from_dict(json.loads(row[0]))

    def list_by_context(self, context_id: str) -> tuple[Task, ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload FROM a2a_tasks WHERE context_id=? ORDER BY id",
                (context_id,),
            ).fetchall()
        return tuple(Task.from_dict(json.loads(row[0])) for row in rows)

    def list_all(self) -> tuple[Task, ...]:
        """全部任务（按 id 排序）。面板观测与排障要看得到全量。"""
        with self._lock:
            rows = self._conn.execute("SELECT payload FROM a2a_tasks ORDER BY id").fetchall()
        return tuple(Task.from_dict(json.loads(row[0])) for row in rows)

    def __len__(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM a2a_tasks").fetchone()[0])


def _row_to_conversation(row: tuple[Any, ...]) -> Conversation:
    return Conversation(
        id=str(row[0]),
        scope=ChatScope(tenant_id=str(row[1]), owner_id=str(row[2])),
        created_at=str(row[4]),
        title=str(row[3]),
        seq=int(row[5]),
    )


def _row_to_message(row: tuple[Any, ...]) -> ChatMessage:
    return ChatMessage(
        seq=int(row[0]),
        role=str(row[1]),
        text=str(row[2]),
        payload=json.loads(row[3]),
        created_at=str(row[4]),
    )
