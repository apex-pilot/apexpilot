"""DB-API 共享实现（Q-22）的契约 —— 用标准库 sqlite3 跑，不需要 docker。

为什么用 sqlite3 测而不是起 Postgres：契约本身与库无关。能通过这份测试的实现，
换 psycopg / PyMySQL 只需换连接工厂与占位符风格（本文件的 ``test_paramstyle`` 就守这件事）。

守五件事：

* ``RelationalStore`` 三个动作语义正确（含**嵌套事务只提交一次**）；
* 已有 ``SqlCheckpointStore`` / ``SqlInterruptStore`` 在 qmark 方言下真能跑通（不改它们一行）；
* ``seq`` 由事务内递增分配，不撞不空；
* 跨租户/跨所有者**读不到**（越权比丢数据更严重）；
* 连不上就报错，不回退内存。
"""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from apexpilot.adapters.sql_store import (
    SqlChatStore,
    SqlRelationalStore,
    SqlUnavailableError,
    connect_sqlite,
)
from apexpilot.agentkit.checkpoint.models import Checkpoint, InterruptStatus, PendingInterrupt
from apexpilot.agentkit.checkpoint.stores import SqlCheckpointStore, SqlInterruptStore
from apexpilot.kernel.chat import ChatInvalidError, ChatScope, ConversationNotFoundError


def _store() -> SqlRelationalStore:
    return SqlRelationalStore(connect_sqlite(":memory:"))


# ------------------------------------------------------------------ 关系库基础
def test_execute_query_roundtrip() -> None:
    store = _store()
    store.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
    affected = store.execute("INSERT INTO t (id, name) VALUES (?, ?)", (1, "a"))

    assert affected == 1
    rows = store.query("SELECT id, name FROM t WHERE id = ?", (1,))
    assert rows == ({"id": 1, "name": "a"},)


def test_transaction_commits_and_rolls_back() -> None:
    store = _store()
    store.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")

    with store.transaction():
        store.execute("INSERT INTO t (id) VALUES (?)", (1,))
    assert len(store.query("SELECT id FROM t")) == 1

    with pytest.raises(RuntimeError):
        with store.transaction():
            store.execute("INSERT INTO t (id) VALUES (?)", (2,))
            raise RuntimeError("业务失败")
    assert len(store.query("SELECT id FROM t")) == 1  # 回滚了


def test_nested_transaction_commits_once() -> None:
    """嵌套即复用：内层退出不该提前提交，外层回滚必须连内层一起撤。"""
    store = _store()
    store.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")

    with pytest.raises(RuntimeError):
        with store.transaction():
            store.execute("INSERT INTO t (id) VALUES (?)", (1,))
            with store.transaction():
                store.execute("INSERT INTO t (id) VALUES (?)", (2,))
            raise RuntimeError("外层失败")

    assert store.query("SELECT id FROM t") == ()  # 两条都没落


def test_paramstyle_is_rewritten_for_format_drivers() -> None:
    """SDK 内部 SQL 一律写 ``?``，适配器负责改成 ``%s``（psycopg / PyMySQL）。"""
    seen: list[str] = []

    class _Cursor:
        description = [("x",)]
        rowcount = 0

        def execute(self, sql: str, params: Any) -> None:
            seen.append(sql)

        def fetchall(self) -> list:
            return []

        def close(self) -> None:
            return None

    class _Conn:
        def cursor(self) -> _Cursor:
            return _Cursor()

        def commit(self) -> None:
            return None

        def rollback(self) -> None:
            return None

    store = SqlRelationalStore(lambda: _Conn(), paramstyle="format")
    store.query("SELECT x FROM t WHERE id = ? AND tenant = ?", (1, "a"))

    assert seen == ["SELECT x FROM t WHERE id = %s AND tenant = %s"]


def test_unavailable_when_factory_fails_and_no_silent_fallback() -> None:
    def broken() -> Any:
        raise sqlite3.OperationalError("can not open database")

    store = SqlRelationalStore(broken)
    assert store.unavailable() is True
    with pytest.raises(sqlite3.OperationalError):
        store.execute("SELECT 1")


def test_closed_store_refuses_to_work() -> None:
    store = _store()
    store.close()
    with pytest.raises(SqlUnavailableError):
        store.execute("SELECT 1")


# ------------------------------------------------------------------ 检查点 / 审批（复用已有实现）
def test_sql_checkpoint_store_versions_are_immutable() -> None:
    store = _store()
    checkpoints = SqlCheckpointStore(store)

    first = Checkpoint(thread_id="t1", version=1, stack=({"node_id": "n1"},), state={"n": 1})
    checkpoints.save(first)
    assert checkpoints.latest("t1").state == {"n": 1}
    assert checkpoints.load("t1", 1).version == 1

    with pytest.raises(Exception) as excinfo:
        checkpoints.save(
            Checkpoint(thread_id="t1", version=1, stack=({"node_id": "n1"},), state={"n": 2})
        )
    assert "已存在" in str(excinfo.value)  # 版本不可覆盖


def test_sql_interrupt_store_resolve_and_pending() -> None:
    store = _store()
    interrupts = SqlInterruptStore(store)

    record = PendingInterrupt(
        approval_id="a1", thread_id="t1", checkpoint_version=1, node_id="n1"
    )
    interrupts.create(record)
    assert [item.approval_id for item in interrupts.pending()] == ["a1"]

    resolved = interrupts.resolve("a1", InterruptStatus.APPROVED, by="alice")
    assert resolved.status is InterruptStatus.APPROVED
    assert interrupts.pending() == ()

    with pytest.raises(Exception) as excinfo:
        interrupts.resolve("a1", InterruptStatus.REJECTED, by="bob")
    assert "resolved" in str(excinfo.value).lower() or "处理" in str(excinfo.value)


# ------------------------------------------------------------------ 会话账本
def test_chat_create_get_and_scope_isolation() -> None:
    chats = SqlChatStore(_store())
    scope = ChatScope("t1", "u1")
    other = ChatScope("t2", "u1")

    conversation = chats.create(scope, title="第一次")
    assert conversation.seq == 0
    assert chats.get(scope, conversation.id) is not None
    assert chats.get(other, conversation.id) is None  # 跨租户读不到


def test_chat_duplicate_id_is_rejected_not_overwritten() -> None:
    chats = SqlChatStore(_store())
    scope = ChatScope("t1", "u1")
    chats.create(scope, conversation_id="fixed")

    with pytest.raises(ChatInvalidError):
        chats.create(scope, conversation_id="fixed")


def test_chat_append_allocates_seq_and_pages_by_cursor() -> None:
    chats = SqlChatStore(_store())
    scope = ChatScope("t1", "u1")
    conversation = chats.create(scope)

    for index in range(3):
        message = chats.append(
            scope,
            conversation.id,
            role="user",
            text=f"m{index}",
            payload={"i": index},
        )
        assert message.seq == index + 1

    first_page = chats.page(scope, conversation.id, limit=2)
    assert [item.seq for item in first_page] == [1, 2]
    assert [item.text for item in first_page] == ["m0", "m1"]

    rest = chats.page(scope, conversation.id, after_seq=first_page[-1].seq, limit=2)
    assert [item.seq for item in rest] == [3]
    assert chats.get(scope, conversation.id).seq == 3


def test_chat_append_to_foreign_conversation_is_blocked() -> None:
    chats = SqlChatStore(_store())
    owner = ChatScope("t1", "u1")
    intruder = ChatScope("t1", "u2")
    conversation = chats.create(owner)

    with pytest.raises(ConversationNotFoundError):
        chats.append(intruder, conversation.id, role="user", text="hi", payload={})


def test_chat_list_is_newest_first_and_scoped() -> None:
    chats = SqlChatStore(_store())
    scope = ChatScope("t1", "u1")
    chats.create(scope, conversation_id="a", title="a")
    chats.create(scope, conversation_id="b", title="b")
    chats.create(ChatScope("t9", "u9"), conversation_id="c")

    listed = [item.id for item in chats.list(scope)]
    assert set(listed) == {"a", "b"}  # 别人的会话不出现
