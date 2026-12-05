"""会话池：上限、等待、超时、回收、异常丢弃、关闭，以及「清理不持锁」。

这个类的难点全在并发与失败路径上，正常借还反而是最容易的一段。所以测试的重点是：

- **上限是真的**：占满之后再来必须等或报错，不能悄悄多建一条；
- **异常不能把坏连接放回池**：出错的那条必须丢弃（并且要调 closer）；
- **工厂在锁外调用**：创建慢的时候不能让所有人排队；
- **清理在锁外执行**：closer 可能阻塞（关 socket / 回滚事务），持锁关会卡住整个池。

时间相关的用例一律注入 ``clock`` 或 ``acquire_timeout``，不靠 ``sleep`` 撞运气。
需要真多线程的三处（等待唤醒、锁外创建、锁外清理）用 ``Event`` 对齐时序，避免 flaky。
"""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest

from apexpilot.adapters.session import PooledSessionProvider, SessionPoolError


class _Conn:
    """一条假会话。带 ``closed`` 标记，方便断言「关闭了几条、关的是哪条」。"""

    def __init__(self, index: int) -> None:
        self.index = index
        self.closed = False

    def __repr__(self) -> str:  # pragma: no cover - 只用于失败信息
        return f"<Conn #{self.index}{' closed' if self.closed else ''}>"


class _Factory:
    """按序发号，并记录创建次数。"""

    def __init__(self) -> None:
        self.created: list[_Conn] = []
        self._lock = threading.Lock()

    def __call__(self) -> _Conn:
        with self._lock:
            conn = _Conn(len(self.created))
            self.created.append(conn)
            return conn


def _closer(closed: list[_Conn]) -> Any:
    def _close(conn: _Conn) -> None:
        conn.closed = True
        closed.append(conn)

    return _close


# ------------------------------------------------------------ 正常借还


def test_borrow_and_return() -> None:
    """#1 借出去的能还回来，``stats`` 从 in_use 回到 idle。"""
    factory = _Factory()
    provider = PooledSessionProvider(factory, max_size=2)

    with provider.session() as conn:
        assert isinstance(conn, _Conn)
        assert provider.stats() == {"idle": 0, "in_use": 1, "max_size": 2, "closed": False}

    assert provider.stats() == {"idle": 1, "in_use": 0, "max_size": 2, "closed": False}


def test_same_resource_is_reused() -> None:
    """#2 空闲会话被复用，不会每轮都新建一条（池的意义所在）。"""
    factory = _Factory()
    provider = PooledSessionProvider(factory, max_size=1)

    with provider.session() as first:
        pass
    with provider.session() as second:
        pass

    assert first is second
    assert len(factory.created) == 1


def test_stats_is_a_snapshot() -> None:
    """#3 ``stats`` 返回调用那一刻的快照，之后池的变化不影响它。"""
    provider = PooledSessionProvider(_Factory(), max_size=3)
    snapshot = provider.stats()

    with provider.session():
        pass

    assert snapshot == {"idle": 0, "in_use": 0, "max_size": 3, "closed": False}
    assert provider.stats()["idle"] == 1


# ------------------------------------------------------------ 上限与等待


def test_max_size_is_enforced() -> None:
    """#4 占满上限后再借必须报错，不能超发。"""
    provider = PooledSessionProvider(_Factory(), max_size=1, acquire_timeout=0.05)

    with provider.session():
        with pytest.raises(SessionPoolError, match="等待空闲会话超时"):
            with provider.session():
                pass


def test_timeout_message_carries_numbers() -> None:
    """#5 超时报错要能自解释：写清等了多久、上限几条，否则线上只能靠猜。"""
    provider = PooledSessionProvider(_Factory(), max_size=2, acquire_timeout=0.05)

    with provider.session(), provider.session():
        with pytest.raises(SessionPoolError) as excinfo:
            with provider.session():
                pass

    message = str(excinfo.value)
    assert "0.05s" in message
    assert "上限 2" in message


def test_waiter_wakes_up_on_release() -> None:
    """#6 等待者能在别人归还时被唤醒，而不是干等到超时。"""
    provider = PooledSessionProvider(_Factory(), max_size=1, acquire_timeout=5.0)
    entered = threading.Event()
    errors: list[BaseException] = []

    def _waiter() -> None:
        try:
            with provider.session():
                entered.set()
        except BaseException as exc:  # pragma: no cover - 失败时把原因带回主线程
            errors.append(exc)

    with provider.session() as held:
        thread = threading.Thread(target=_waiter, daemon=True)
        thread.start()
        # 先确认对方确实在等（不然「拿到会话」可能只是抢在了前面）
        time.sleep(0.05)
        assert not entered.is_set()
        assert provider.stats()["in_use"] == 1
        assert held is not None

    thread.join(timeout=5)
    assert errors == []
    assert entered.is_set()


def test_infinite_wait_when_timeout_is_none() -> None:
    """#7 ``acquire_timeout=None`` 表示一直等：归还后拿到，且不因等待报错。"""
    provider = PooledSessionProvider(_Factory(), max_size=1, acquire_timeout=None)
    done = threading.Event()
    errors: list[BaseException] = []

    def _waiter() -> None:
        try:
            with provider.session():
                done.set()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    with provider.session():
        thread = threading.Thread(target=_waiter, daemon=True)
        thread.start()
        time.sleep(0.05)
        assert not done.is_set()

    thread.join(timeout=5)
    assert errors == []
    assert done.is_set()


# ------------------------------------------------------------ 失败路径


def test_exception_discards_resource() -> None:
    """#8 出异常的那条会话被丢弃并关闭，绝不回到池里给下一个人。"""
    factory = _Factory()
    closed: list[_Conn] = []
    provider = PooledSessionProvider(factory, max_size=2, closer=_closer(closed))

    with pytest.raises(RuntimeError, match="事务炸了"):
        with provider.session():
            raise RuntimeError("事务炸了")

    assert provider.stats() == {"idle": 0, "in_use": 0, "max_size": 2, "closed": False}
    assert len(closed) == 1

    with provider.session() as fresh:
        assert fresh is not closed[0]
        assert fresh.index == 1
    assert len(factory.created) == 2


def test_success_path_does_not_call_closer() -> None:
    """#9 正常归还时不应调 closer —— 否则等于每次都重建，池白做。"""
    closed: list[_Conn] = []
    provider = PooledSessionProvider(_Factory(), max_size=1, closer=_closer(closed))

    with provider.session():
        pass

    assert closed == []


def test_factory_error_releases_the_slot() -> None:
    """#10 工厂抛错必须把名额还回去，否则失败几次池就永久卡死。"""
    attempts: list[int] = []

    def _factory() -> _Conn:
        attempts.append(len(attempts))
        if len(attempts) == 1:
            raise ConnectionError("数据库连不上")
        return _Conn(1)

    provider = PooledSessionProvider(_factory, max_size=1, acquire_timeout=1.0)

    with pytest.raises(ConnectionError, match="数据库连不上"):
        with provider.session():
            pass

    assert provider.stats()["in_use"] == 0
    with provider.session() as conn:
        assert conn.index == 1
    assert len(attempts) == 2


def test_closer_failure_is_swallowed() -> None:
    """#11 closer 自己抛错不该把调用方带崩：清理是尽力而为。"""

    def _bad_close(conn: _Conn) -> None:
        raise OSError("close 失败")

    provider = PooledSessionProvider(_Factory(), max_size=1, closer=_bad_close)

    with pytest.raises(ValueError, match="业务错"):
        with provider.session():
            raise ValueError("业务错")

    assert provider.stats()["in_use"] == 0

    with provider.session() as conn:  # 池仍然可用
        assert conn is not None
    assert provider.close() == 1


def test_factory_runs_outside_the_lock() -> None:
    """#12 工厂在锁外调用：创建慢时不该把整个池串行化。"""
    creating = threading.Event()
    release = threading.Event()
    calls: list[int] = []

    def _factory() -> _Conn:
        calls.append(len(calls))
        if len(calls) == 1:
            creating.set()
            release.wait(timeout=5)  # 第一条故意卡住
        return _Conn(len(calls))

    provider = PooledSessionProvider(_factory, max_size=2, acquire_timeout=2.0)

    holder: dict[str, Any] = {}

    def _first() -> None:
        with provider.session() as conn:
            holder["first"] = conn
            while "second" not in holder:
                time.sleep(0.01)

    thread = threading.Thread(target=_first, daemon=True)
    thread.start()
    assert creating.wait(timeout=5)

    started = time.monotonic()
    with provider.session() as second:
        holder["second"] = second
        release.set()
    elapsed = time.monotonic() - started

    thread.join(timeout=5)
    assert elapsed < 1.0, f"第二条会话被第一条的创建阻塞了 {elapsed:.2f}s，说明工厂在锁内"
    assert second is not holder["first"]


# ------------------------------------------------------------ 空闲回收


def test_idle_timeout_evicts_on_next_acquire() -> None:
    """#13 空闲超时的会话在下次获取时被丢弃并关闭，随后建新的。"""
    now = [1000.0]
    closed: list[_Conn] = []
    provider = PooledSessionProvider(
        _Factory(),
        max_size=1,
        idle_timeout=10.0,
        closer=_closer(closed),
        clock=lambda: now[0],
    )

    with provider.session() as stale:
        pass
    now[0] += 11.0  # 超过 idle_timeout

    with provider.session() as fresh:
        assert fresh is not stale

    assert closed == [stale]
    assert stale.closed is True


def test_idle_within_timeout_is_kept() -> None:
    """#14 没超时的空闲会话要留着复用，不能一有动作就清空。"""
    now = [1000.0]
    closed: list[_Conn] = []
    provider = PooledSessionProvider(
        _Factory(),
        max_size=1,
        idle_timeout=10.0,
        closer=_closer(closed),
        clock=lambda: now[0],
    )

    with provider.session() as first:
        pass
    now[0] += 9.0

    with provider.session() as second:
        pass

    assert second is first
    assert closed == []


def test_idle_timeout_none_never_evicts() -> None:
    """#15 ``idle_timeout=None`` 表示永不回收：时间怎么走都复用同一条。"""
    now = [1000.0]
    closed: list[_Conn] = []
    provider = PooledSessionProvider(
        _Factory(),
        max_size=1,
        idle_timeout=None,
        closer=_closer(closed),
        clock=lambda: now[0],
    )

    with provider.session() as first:
        pass
    now[0] += 10_000.0

    with provider.session() as second:
        pass

    assert second is first
    assert closed == []


def test_closer_runs_outside_the_lock() -> None:
    """#16 回收时的关闭发生在锁外：closer 阻塞时别人还能读 ``stats``。"""
    now = [1000.0]
    entered = threading.Event()

    def _slow_close(conn: _Conn) -> None:
        entered.set()
        time.sleep(0.2)  # 模拟关闭一条慢连接

    provider = PooledSessionProvider(
        _Factory(),
        max_size=1,
        idle_timeout=1.0,
        closer=_slow_close,
        clock=lambda: now[0],
    )

    with provider.session():
        pass
    now[0] += 5.0

    def _borrow() -> None:
        with provider.session():
            pass

    thread = threading.Thread(target=_borrow, daemon=True)
    thread.start()
    assert entered.wait(timeout=5)

    started = time.monotonic()
    provider.stats()
    elapsed = time.monotonic() - started

    thread.join(timeout=5)
    assert elapsed < 0.15, f"closer 执行期间 stats 被阻塞了 {elapsed:.2f}s，说明清理持锁"


# ------------------------------------------------------------ 关闭


def test_close_discards_idle_sessions() -> None:
    """#17 ``close`` 清掉空闲会话并返回清理条数。"""
    closed: list[_Conn] = []
    provider = PooledSessionProvider(_Factory(), max_size=3, closer=_closer(closed))

    with provider.session(), provider.session():
        pass
    assert provider.stats()["idle"] == 2

    assert provider.close() == 2
    assert len(closed) == 2
    assert provider.stats() == {"idle": 0, "in_use": 0, "max_size": 3, "closed": True}


def test_close_rejects_new_acquire() -> None:
    """#18 关闭后再借一律报错，且错误说得清原因。"""
    provider = PooledSessionProvider(_Factory(), max_size=1)
    provider.close()

    with pytest.raises(SessionPoolError, match="已关闭"):
        with provider.session():
            pass


def test_close_while_in_use_defers_to_release() -> None:
    """#19 在用会话不强行关（那会让持有方莫名拿到异常），归还时才关。"""
    closed: list[_Conn] = []
    provider = PooledSessionProvider(_Factory(), max_size=1, closer=_closer(closed))

    with provider.session() as conn:
        assert provider.close() == 0  # 没有空闲的，清理 0 条
        assert closed == []

    assert closed == [conn]
    assert conn.closed is True
    assert provider.stats()["in_use"] == 0


def test_close_is_idempotent() -> None:
    """#20 重复关闭不报错、不重复清理。"""
    closed: list[_Conn] = []
    provider = PooledSessionProvider(_Factory(), max_size=1, closer=_closer(closed))

    with provider.session():
        pass

    assert provider.close() == 1
    assert provider.close() == 0
    assert len(closed) == 1


# ------------------------------------------------------------ 参数校验


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"max_size": 0}, "max_size"),
        ({"idle_timeout": 0}, "idle_timeout"),
        ({"idle_timeout": -1}, "idle_timeout"),
        ({"acquire_timeout": 0}, "acquire_timeout"),
        ({"acquire_timeout": -0.5}, "acquire_timeout"),
    ],
)
def test_invalid_arguments(kwargs: dict[str, Any], message: str) -> None:
    """#21 非法参数在构造期就拒，别等到线上第一次借会话才炸。"""
    with pytest.raises(ValueError, match=message):
        PooledSessionProvider(_Factory(), **kwargs)


def test_factory_must_be_callable() -> None:
    """#22 工厂不可调用时报 ``TypeError``，而不是等到第一次获取。"""
    with pytest.raises(TypeError, match="factory"):
        PooledSessionProvider("not-a-callable")  # type: ignore[arg-type]


# ------------------------------------------------------------ 并发


def test_concurrent_borrow_never_exceeds_max_size() -> None:
    """#23 多线程压一轮：并发数从不超过上限，全部归还后会话条数不超过上限。"""
    max_size = 3
    factory = _Factory()
    provider = PooledSessionProvider(factory, max_size=max_size, acquire_timeout=5.0)

    lock = threading.Lock()
    current = [0]
    peak = [0]
    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            for _ in range(10):
                with provider.session():
                    with lock:
                        current[0] += 1
                        peak[0] = max(peak[0], current[0])
                    time.sleep(0.001)
                    with lock:
                        current[0] -= 1
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_worker, daemon=True) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert peak[0] <= max_size
    assert len(factory.created) <= max_size
    assert provider.stats() == {
        "idle": len(factory.created),
        "in_use": 0,
        "max_size": max_size,
        "closed": False,
    }
