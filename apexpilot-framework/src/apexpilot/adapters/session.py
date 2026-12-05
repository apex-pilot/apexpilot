"""通用会话池：按需创建、上限、空闲回收、用完归还。

``SessionProvider`` 协议只声明了 ``session() -> Any``（一个上下文管理器），因为它
要适配的东西差异太大（数据库连接、HTTP 客户端、Redis、浏览器上下文）。但它们
共享同一套骨架：**有上限、可复用、空闲要收、出错别放回池**。这就是本实现。

零依赖：只用 ``threading`` + ``time`` + ``contextlib``。

三个容易写错的地方，实现里都做了取舍：

1. **工厂在锁外调用**。连接建立可能耗时几百毫秒甚至阻塞在网络 IO；持锁创建会把
   整个池串行化，吞吐直接退化成 1。
2. **出异常时丢弃资源而不是归还**。出错后的连接状态未知（事务未回滚、协议错位），
   放回池里等于把坏连接递给下一个调用方——那种故障表现为「偶发的、无法复现的奇怪
   报错」，极难定位。
3. **空闲超时惰性清理**。清理发生在下一次获取时，不开后台线程：SDK 不该为了回收
   几条空闲连接而常驻一个线程，那会让「import 即零副作用」这条纪律破功。
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

__all__ = ("PooledSessionProvider", "SessionPoolError")


class SessionPoolError(RuntimeError):
    """池已关闭、等待超时，或工厂创建失败（后者会原样抛出工厂的异常）。"""


class PooledSessionProvider:
    """有上限的会话池。

    :param factory: 创建一条新会话的工厂（无参可调用）。
    :param max_size: 同时存在的会话上限（在用的 + 空闲的）。
    :param idle_timeout: 空闲超过这么多秒的会话在下次获取时丢弃；``None`` 表示不回收。
    :param acquire_timeout: 等空闲会话的上限秒数；``None`` 表示一直等。
    :param closer: 丢弃 / 关闭一条会话时的清理函数（如 ``conn.close``）。
    :param clock: 时间源，测试可注入。
    """

    __slots__ = (
        "_acquire_timeout",
        "_clock",
        "_closed",
        "_closer",
        "_cond",
        "_factory",
        "_idle_timeout",
        "_in_use",
        "_max_size",
        "_pool",
    )

    def __init__(
        self,
        factory: Callable[[], Any],
        *,
        max_size: int = 8,
        idle_timeout: Optional[float] = 300.0,
        acquire_timeout: Optional[float] = 10.0,
        closer: Optional[Callable[[Any], None]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not callable(factory):
            raise TypeError("factory 必须可调用")
        if max_size < 1:
            raise ValueError(f"max_size 至少为 1，当前 {max_size}")
        if idle_timeout is not None and idle_timeout <= 0:
            raise ValueError(f"idle_timeout 必须为正数或 None，当前 {idle_timeout}")
        if acquire_timeout is not None and acquire_timeout <= 0:
            raise ValueError(f"acquire_timeout 必须为正数或 None，当前 {acquire_timeout}")

        self._factory = factory
        self._max_size = max_size
        self._idle_timeout = idle_timeout
        self._acquire_timeout = acquire_timeout
        self._closer = closer
        self._clock = clock
        self._cond = threading.Condition()
        self._pool: list[tuple[Any, float]] = []
        self._in_use = 0
        self._closed = False

    # ------------------------------------------------------------------ 协议
    @contextmanager
    def session(self) -> Iterator[Any]:
        """借一条会话。``with provider.session() as s:`` 用完自动归还。

        出异常时**丢弃**而不是归还（见模块文档第 2 条）。
        """
        resource = self._acquire()
        try:
            yield resource
        except BaseException:
            self._discard(resource)
            raise
        else:
            self._release(resource)

    # ------------------------------------------------------------------ 观测
    def stats(self) -> dict[str, Any]:
        with self._cond:
            return {
                "idle": len(self._pool),
                "in_use": self._in_use,
                "max_size": self._max_size,
                "closed": self._closed,
            }

    def close(self) -> int:
        """关闭池：拒绝新的获取，并清理当前空闲的会话。返回清理条数。

        在用的会话不强行关闭——它们可能正被一个调用方持有着，强行关掉会让对方
        在毫无防备时拿到异常。归还时会被关掉。
        """
        with self._cond:
            self._closed = True
            idle, self._pool = self._pool, []
            self._cond.notify_all()
        for resource, _ in idle:
            self._close_quietly(resource)
        return len(idle)

    # ------------------------------------------------------------------ 内部
    def _acquire(self) -> Any:
        deadline = (
            None
            if self._acquire_timeout is None
            else time.monotonic() + self._acquire_timeout
        )
        reserved = False

        while True:
            expired: list[Any] = []
            # ``finally`` 包住 ``with``：无论这一轮是返回、跳出、继续等还是抛错，
            # 锁都会先释放，再执行清理函数。这是「清理不持锁」的实现点——
            # 清理一条连接可能阻塞（close 一个 socket / 回滚事务），持锁会卡住所有人。
            try:
                with self._cond:
                    if self._closed:
                        raise SessionPoolError("会话池已关闭，不能再获取会话")
                    expired = self._evict_expired_locked()
                    if self._pool:
                        resource, _ = self._pool.pop()
                        self._in_use += 1
                        return resource
                    if self._in_use < self._max_size:
                        # 先在锁内占住名额，再出锁创建：避免创建期间并发者把名额抢超
                        self._in_use += 1
                        reserved = True
                        break
                    if deadline is None:
                        self._cond.wait()
                        continue
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise SessionPoolError(
                            f"等待空闲会话超时（{self._acquire_timeout}s，上限 {self._max_size}）"
                        )
                    self._cond.wait(remaining)
            finally:
                for stale in expired:
                    self._close_quietly(stale)

        if not reserved:  # pragma: no cover - 逻辑上不会到，留着防御将来改坏
            raise SessionPoolError("内部状态异常：既没取到空闲会话也没占到名额")

        try:
            return self._factory()
        except BaseException:
            # 创建失败要把名额还回去，否则失败几次池就永久卡死了
            with self._cond:
                self._in_use -= 1
                self._cond.notify()
            raise

    def _release(self, resource: Any) -> None:
        close_now = False
        with self._cond:
            self._in_use -= 1
            if self._closed:
                close_now = True
            else:
                self._pool.append((resource, self._clock()))
            self._cond.notify()
        if close_now:
            self._close_quietly(resource)

    def _discard(self, resource: Any) -> None:
        with self._cond:
            self._in_use -= 1
            self._cond.notify()
        self._close_quietly(resource)

    def _evict_expired_locked(self) -> list[Any]:
        """剔除空闲超时的会话，**把被剔除的返回给调用方**。调用方必须持有锁。

        只做剔除、不在这里关：关闭可能阻塞，必须在锁外执行（见 ``_acquire`` 的
        ``finally``）。这个方法一旦自己动手关，就等于持锁关闭。
        """
        if self._idle_timeout is None or not self._pool:
            return []
        now = self._clock()
        alive: list[tuple[Any, float]] = []
        expired: list[Any] = []
        for resource, last_used in self._pool:
            if now - last_used > self._idle_timeout:
                expired.append(resource)
            else:
                alive.append((resource, last_used))
        self._pool = alive
        return expired

    def _close_quietly(self, resource: Any) -> None:
        if self._closer is None:
            return
        try:
            self._closer(resource)
        except Exception:  # noqa: BLE001 - 清理失败不该把调用方的流程带崩
            return
