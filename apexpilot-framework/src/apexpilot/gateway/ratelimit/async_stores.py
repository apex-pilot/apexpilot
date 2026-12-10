"""计数存储（异步）：与 :mod:`stores` 同语义，只把 IO 换成 ``await``。

为什么要有一份异步的：宿主用的 Redis / 关系库客户端基本都是异步的
（``redis.asyncio``），同步接口只能靠「在事件循环里发同步请求」绕过，代价是整个循环
被堵住——而限流恰好发生在每个请求的入口，堵在这里等于全站排队。

协议与内存实现都给一份，宿主照着实现 :class:`AsyncBucketStore` 就能换存储，
调用方（``AsyncRateLimitService``）一行不改。
"""

from __future__ import annotations

import asyncio
from typing import Protocol

from .models import RateLimit

__all__ = ("AsyncBucketStore", "AsyncMemoryBucketStore")

#: 浮点误差容忍。令牌按秒补充，0.9999999 个令牌在语义上就是 1 个。
_EPSILON = 1e-9


class AsyncBucketStore(Protocol):
    """桶状态存储（异步）。实现必须保证单次 :meth:`take` 的原子性。"""

    async def take(
        self, key: str, limit: RateLimit, *, cost: float, now: float
    ) -> tuple[bool, float, float]:
        """扣 ``cost`` 个令牌。返回 ``(是否放行, 剩余, retry_after)``。"""
        ...

    async def peek(self, key: str, limit: RateLimit, *, now: float) -> float:
        """只看剩余，不扣减。"""
        ...

    async def reset(self, key: str | None = None) -> None:
        """清空某个键（或全部）。"""
        ...

    async def keys(self) -> tuple[str, ...]:
        """当前有状态的键。"""
        ...


class AsyncMemoryBucketStore:
    """单机内存桶（异步）。

    锁用 ``asyncio.Lock`` 而不是 ``threading.Lock``：异步实现只可能被事件循环调用，
    用线程锁反而会在同一循环里制造无谓的切换。
    """

    __slots__ = ("_buckets", "_lock")

    def __init__(self) -> None:
        #: key -> (剩余令牌, 上次补充时间)
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = asyncio.Lock()

    async def take(
        self, key: str, limit: RateLimit, *, cost: float, now: float
    ) -> tuple[bool, float, float]:
        async with self._lock:
            tokens, last = self._buckets.get(key, (float(limit.capacity), now))
            tokens = _refill(tokens, last, now, limit)

            if tokens + _EPSILON < cost:
                retry_after = (cost - tokens) / limit.refill_per_second
                # 存回去时不把 tokens 截断到 0：负数会让「补充」算得更慢，
                # 而正确语义是「欠的额度只影响这一次的 retry_after」。
                self._buckets[key] = (tokens, now)
                return False, tokens, retry_after

            remaining = tokens - cost
            self._buckets[key] = (remaining, now)
            return True, remaining, 0.0

    async def peek(self, key: str, limit: RateLimit, *, now: float) -> float:
        async with self._lock:
            tokens, last = self._buckets.get(key, (float(limit.capacity), now))
            return _refill(tokens, last, now, limit)

    async def reset(self, key: str | None = None) -> None:
        async with self._lock:
            if key is None:
                self._buckets.clear()
            else:
                self._buckets.pop(key, None)

    async def keys(self) -> tuple[str, ...]:
        async with self._lock:
            return tuple(sorted(self._buckets))


def _refill(tokens: float, last: float, now: float, limit: RateLimit) -> float:
    """按流逝时间补令牌，上限是桶容量。

    ``max(0.0, now - last)`` 是必须的：注入的时钟可能被测试往回拨，
    负数流逝时间会让令牌**减少**，表现成「时钟校准后额度凭空消失」。
    """
    elapsed = max(0.0, now - last)
    return min(float(limit.capacity), tokens + elapsed * limit.refill_per_second)
