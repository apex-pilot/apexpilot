"""幂等执行：同一函数、同一组参数，在 TTL 内只**真正执行一次**。

**与 HTTP 幂等中间件的区别**（``adapters/http/middleware.py``）：那边按
``Idempotency-Key`` 去重一整个请求，作用在一次 HTTP 交互上；业务内部的重试
（模型调用重试、工具批量重试、定时任务补偿）根本不经过中间件。这里管的是后者。

**为什么不是「先查缓存、没有就执行」**：并发下会漏——两个调用者同时查到没有，
然后各执行一次。所以必须按 key 加锁 + 拿到锁后**双检**（等锁期间别人可能已经算完）。

**为什么失败不缓存**：第一次抛异常就写进缓存的话，后续调用会一直复用那次失败，
重试语义直接失效。这里只在成功返回后写。
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import inspect
import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol

__all__ = (
    "DEFAULT_TTL_SECONDS",
    "IdempotencyStore",
    "MemoryIdempotencyStore",
    "idempotent",
)

#: 默认复用窗口（秒）。到期只影响「下次是否复用结果」，不影响正在执行的那次。
DEFAULT_TTL_SECONDS = 300.0


@dataclass(frozen=True)
class _Record:
    value: Any
    expires_at: float


class IdempotencyStore(Protocol):
    """去重记录的存取。宿主换 Redis / 库表只需实现这四个方法。

    ``lock_for`` / ``async_lock_for`` 要求**同一个 key 返回同一个锁对象**：
    这是「同 key 并发只执行一次」的实现基础，不是可选优化。
    """

    def get(self, key: str) -> Optional[_Record]: ...

    def put(self, key: str, value: Any, *, ttl: float) -> None: ...

    def drop(self, key: str) -> None: ...

    def lock_for(self, key: str) -> threading.Lock: ...

    def async_lock_for(self, key: str) -> asyncio.Lock: ...


class MemoryIdempotencyStore:
    """进程内实现：一张 dict 存结果，两张 dict 存锁（同步 / 异步各一套）。

    同步与异步用两套锁是刻意的：`threading.Lock` 在协程里持有会阻塞整个事件循环，
    而 `asyncio.Lock` 在多线程里没有意义。代价是「同一个 key 同时被同步与异步包装调用」
    时不互斥——同一个函数只有一种形态，现实中不会混。
    """

    __slots__ = ("_async_locks", "_locks", "_lock", "_records")

    def __init__(self) -> None:
        self._records: dict[str, _Record] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._async_locks: dict[str, asyncio.Lock] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ 记录
    def get(self, key: str) -> Optional[_Record]:
        with self._lock:
            record = self._records.get(key)
            if record is None:
                return None
            if record.expires_at <= time.monotonic():
                # 过期就地清掉：否则失败的记录会一直占内存到下次同 key 调用
                self._records.pop(key, None)
                return None
            return record

    def put(self, key: str, value: Any, *, ttl: float) -> None:
        with self._lock:
            self._records[key] = _Record(value=value, expires_at=time.monotonic() + ttl)

    def drop(self, key: str) -> None:
        with self._lock:
            self._records.pop(key, None)

    # ------------------------------------------------------------------ 锁
    def lock_for(self, key: str) -> threading.Lock:
        with self._lock:
            return self._locks.setdefault(key, threading.Lock())

    def async_lock_for(self, key: str) -> asyncio.Lock:
        with self._lock:
            return self._async_locks.setdefault(key, asyncio.Lock())

    def __len__(self) -> int:
        with self._lock:
            return len(self._records)


def _fingerprint(func_name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
    """参数指纹：函数名 + 序列化后的参数。

    用 ``default=repr`` 而不是直接 ``str``：做不到 JSON 化时退回 repr 是可接受的——
    指纹只用来自查重，不参与持久化契约。**换成 repr 会让「两次参数内容相同但对象
    不同」的调用算出不同 key**，所以优先 JSON。
    """
    try:
        material = json.dumps([args, kwargs], ensure_ascii=False, sort_keys=True, default=repr)
    except (TypeError, ValueError):  # pragma: no cover - default=repr 已经兜住了
        material = repr((args, kwargs))
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
    return f"{func_name}:{digest}"


def idempotent(
    fn: Optional[Callable[..., Any]] = None,
    *,
    key: Optional[Callable[..., str]] = None,
    ttl: float = DEFAULT_TTL_SECONDS,
    store: Optional[IdempotencyStore] = None,
) -> Any:
    """把函数变成「同 key 在 TTL 内只执行一次」。同步与异步函数都支持。

    用法::

        @idempotent
        def charge(order_id: str) -> str: ...

        @idempotent(key=lambda user_id, **_: f"welcome:{user_id}", ttl=60)
        async def send_welcome(user_id: str) -> None: ...

    :param key: 由参数算 key 的函数。省略时用「函数名 + 参数指纹」。
        **装饰方法时几乎总该显式传它**：默认指纹包含 ``self``，而实例的 repr 里
        带内存地址，同一个对象两次调用也会算出不同 key。
    :param ttl: 复用窗口（秒），必须为正。
    :param store: 记录与锁的存放处，默认每次装饰各自建一个内存实现。想让多个函数
        共享去重表（比如同一业务键在两条路径上都要去重），传同一个 store。
    """
    if not isinstance(ttl, (int, float)) or isinstance(ttl, bool) or ttl <= 0:
        raise ValueError(f"ttl 必须是正数，当前 {ttl!r}")

    def decorate(func: Callable[..., Any]) -> Callable[..., Any]:
        the_store: IdempotencyStore = store if store is not None else MemoryIdempotencyStore()
        func_name = getattr(func, "__qualname__", getattr(func, "__name__", "anonymous"))

        def key_of(args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
            if key is not None:
                return str(key(*args, **kwargs))
            return _fingerprint(func_name, args, kwargs)

        if inspect.iscoroutinefunction(func):

            @functools.wraps(func)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                cache_key = key_of(args, kwargs)
                cached = the_store.get(cache_key)
                if cached is not None:
                    return cached.value
                async with the_store.async_lock_for(cache_key):
                    # 双检：等锁期间前一个调用可能已经算完并写好了结果
                    cached = the_store.get(cache_key)
                    if cached is not None:
                        return cached.value
                    value = await func(*args, **kwargs)
                    the_store.put(cache_key, value, ttl=ttl)
                    return value

            return async_wrapper

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            cache_key = key_of(args, kwargs)
            cached = the_store.get(cache_key)
            if cached is not None:
                return cached.value
            with the_store.lock_for(cache_key):
                cached = the_store.get(cache_key)
                if cached is not None:
                    return cached.value
                value = func(*args, **kwargs)
                the_store.put(cache_key, value, ttl=ttl)
                return value

        return wrapper

    # 支持 @idempotent 与 @idempotent(...) 两种写法
    if fn is not None:
        return decorate(fn)
    return decorate
