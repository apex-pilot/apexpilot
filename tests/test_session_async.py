"""``adapters.session.AsyncPooledSessionProvider``：与同步版同形的异步孪生。

只测差异点（``await`` 等待、async factory/closer、取消），同步版已覆盖的语义不重复
抄一遍——两份实现同形，共用一套断言才有对照价值。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from apexpilot.adapters.session import AsyncPooledSessionProvider, SessionPoolError


class _Conn:
    def __init__(self, index: int) -> None:
        self.index = index
        self.closed = False

    def close(self) -> None:
        self.closed = True


async def test_borrow_and_return_reuses_resource():
    created: list[_Conn] = []

    def factory() -> _Conn:
        conn = _Conn(len(created))
        created.append(conn)
        return conn

    pool = AsyncPooledSessionProvider(factory, max_size=2, closer=lambda c: c.close())
    async with pool.session() as first:
        assert first.index == 0
    async with pool.session() as second:
        assert second is first  # 复用，不新建
    assert pool.stats()["idle"] == 1
    await pool.close()
    assert first.closed is True


async def test_max_size_blocks_until_release():
    pool = AsyncPooledSessionProvider(lambda: _Conn(0), max_size=1, acquire_timeout=0.05)
    holder = pool.session()
    await holder.__aenter__()
    with pytest.raises(SessionPoolError):
        async with pool.session():
            pass
    await holder.__aexit__(None, None, None)
    assert pool.stats()["in_use"] == 0


async def test_async_factory_and_closer_are_supported():
    closed: list[str] = []

    async def factory() -> _Conn:
        await asyncio.sleep(0)
        return _Conn(1)

    async def closer(conn: _Conn) -> None:
        await asyncio.sleep(0)
        closed.append("closed")

    pool = AsyncPooledSessionProvider(factory, max_size=1, closer=closer)
    async with pool.session() as conn:
        assert conn.index == 1
    await pool.close()  # 空闲会话在关闭池时清理
    assert closed == ["closed"]


async def test_exception_discards_resource():
    pool = AsyncPooledSessionProvider(lambda: _Conn(0), max_size=2, closer=lambda c: c.close())
    with pytest.raises(RuntimeError):
        async with pool.session():
            raise RuntimeError("boom")
    assert pool.stats()["idle"] == 0  # 坏会话没有回池
    assert pool.stats()["in_use"] == 0


async def test_factory_failure_returns_slot():
    attempts = {"n": 0}

    def factory() -> _Conn:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise OSError("connect failed")
        return _Conn(0)

    pool = AsyncPooledSessionProvider(factory, max_size=1)
    with pytest.raises(OSError):
        async with pool.session():
            pass
    async with pool.session() as conn:  # 名额已归还，还能再借
        assert conn is not None


async def test_idle_timeout_discards_stale_session():
    now = {"t": 0.0}
    pool = AsyncPooledSessionProvider(
        lambda: _Conn(0),
        max_size=1,
        idle_timeout=10.0,
        clock=lambda: now["t"],
        closer=lambda c: c.close(),
    )
    async with pool.session():
        pass
    now["t"] = 100.0
    async with pool.session() as fresh:
        assert fresh.closed is False  # 陈旧那条被丢弃，新的另建
    assert pool.stats()["idle"] == 1


async def test_close_rejects_new_acquire():
    pool = AsyncPooledSessionProvider(lambda: _Conn(0), max_size=1)
    await pool.close()
    with pytest.raises(SessionPoolError):
        async with pool.session():
            pass


async def test_cancelled_during_factory_returns_the_slot():
    """取消发生在「已占名额、正在建连」之间：名额必须还回去，否则池永久少一格。"""
    gate = asyncio.Event()
    calls = {"n": 0}

    async def factory() -> _Conn:
        calls["n"] += 1
        if calls["n"] == 1:
            await gate.wait()  # 第一次卡在建连上，等被取消
        return _Conn(0)

    pool = AsyncPooledSessionProvider(factory, max_size=1, acquire_timeout=None)
    task = asyncio.create_task(pool.session().__aenter__())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pool.stats()["in_use"] == 0

    gate.set()
    async with pool.session() as conn:  # 名额已归还
        assert conn is not None


async def test_acquire_timeout_message_carries_numbers():
    pool = AsyncPooledSessionProvider(lambda: _Conn(0), max_size=1, acquire_timeout=0.05)
    holder = pool.session()
    await holder.__aenter__()
    with pytest.raises(SessionPoolError) as ei:
        async with pool.session():
            pass
    text = str(ei.value)
    assert "0.05" in text and "1" in text
    await holder.__aexit__(None, None, None)


def test_rejects_bad_config():
    with pytest.raises(ValueError):
        AsyncPooledSessionProvider(lambda: None, max_size=0)
    with pytest.raises(ValueError):
        AsyncPooledSessionProvider(lambda: None, acquire_timeout=0)
    with pytest.raises(TypeError):
        AsyncPooledSessionProvider("not-callable")  # type: ignore[arg-type]


async def test_stats_shape_matches_sync_version():
    pool = AsyncPooledSessionProvider(lambda: _Conn(0), max_size=3)
    stats: dict[str, Any] = pool.stats()
    assert set(stats) == {"idle", "in_use", "max_size", "closed"}
