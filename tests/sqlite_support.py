"""测试专用：``kernel.RelationalStore`` 的最小实现（标准库 sqlite3）。

放在 ``tests/`` 而不是 ``src/``：它不是产品代码，存在的唯一理由是让 SQL 后端能被
**真实驱动**跑起来——用一个假的 store 去测 SQL 后端，等于只测了字符串拼接。

用 sqlite3 而不是某个真实数据库，是因为它属于标准库：既证明了「协议能被真实驱动
满足」，又不给 SDK 增加任何依赖。
"""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager, contextmanager
from typing import Any, AsyncIterator, Iterator, Sequence


class SqliteRelationalStore:
    """``RelationalStore`` 的实现。

    ``isolation_level=None`` 打开 autocommit，事务由 :meth:`transaction` 显式控制——
    否则每次 ``execute`` 都会隐式开事务，``BEGIN`` 会报「已有事务在进行中」。
    """

    def __init__(self) -> None:
        self._conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        cursor = self._conn.execute(sql, tuple(params))
        # sqlite 对 SELECT 返回 -1，对写操作返回受影响行数
        return max(cursor.rowcount, 0)

    def query(self, sql: str, params: Sequence[Any] = ()) -> Sequence[dict[str, Any]]:
        return [dict(row) for row in self._conn.execute(sql, tuple(params))]

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self._conn.execute("BEGIN")
        try:
            yield
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    def close(self) -> None:
        self._conn.close()


class AsyncSqliteRelationalStore:
    """``kernel.AsyncRelationalStore`` 的实现（aiosqlite）。

    与 :class:`SqliteRelationalStore` 是同一个库、同一套 SQL，只是每个动作都 ``await``。
    异步检查点存储的测试用它，这样测到的是真实驱动，而不是一个假的 await 壳子。
    """

    def __init__(self, conn) -> None:
        self._conn = conn

    @classmethod
    async def open(cls) -> "AsyncSqliteRelationalStore":
        import aiosqlite

        conn = await aiosqlite.connect(":memory:", isolation_level=None)
        conn.row_factory = aiosqlite.Row
        return cls(conn)

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        cursor = await self._conn.execute(sql, tuple(params))
        affected = max(cursor.rowcount, 0)
        await cursor.close()
        return affected

    async def query(self, sql: str, params: Sequence[Any] = ()) -> Sequence[dict[str, Any]]:
        cursor = await self._conn.execute(sql, tuple(params))
        rows = await cursor.fetchall()
        await cursor.close()
        return [dict(row) for row in rows]

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        await self._conn.execute("BEGIN")
        try:
            yield
        except Exception:
            await self._conn.execute("ROLLBACK")
            raise
        else:
            await self._conn.execute("COMMIT")

    async def close(self) -> None:
        await self._conn.close()
