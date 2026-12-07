"""计数存储：桶的状态放哪、怎么扣。

``BucketStore`` 是这一层唯一需要替换的东西：单机用 :class:`MemoryBucketStore`，
多实例部署换成 Redis / 数据库实现，**调用方一行不改**。

接口设计成「take 一次拿全」而不是 ``get`` + ``set``：分开两个方法的存储实现
在多实例下必然出现「读—改—写」竞态，而这类竞态的表现是「偶尔多放过几个请求」，
几乎不可能靠测试复现。一次调用内部完成读改写，实现方才有机会用原子操作。

``take`` 的返回值是 ``(放行, 剩余, retry_after)`` 三元组而不是只返回布尔：
拒绝时没有 ``retry_after``，客户端只能盲目重试；放行时没有剩余额度，
就没法回 ``x-ratelimit-remaining``。
"""

from __future__ import annotations

import threading
from typing import Protocol

from .models import RateLimit

__all__ = ("BucketStore", "MemoryBucketStore")

#: 浮点误差容忍。令牌按秒补充，0.9999999 个令牌在语义上就是 1 个。
_EPSILON = 1e-9


class BucketStore(Protocol):
    """桶状态存储。实现必须保证单次 :meth:`take` 的原子性。"""

    def take(
        self, key: str, limit: RateLimit, *, cost: float, now: float
    ) -> tuple[bool, float, float]:
        """扣 ``cost`` 个令牌。返回 ``(是否放行, 剩余, retry_after)``。"""
        ...

    def peek(self, key: str, limit: RateLimit, *, now: float) -> float:
        """只看剩余，不扣减。"""
        ...

    def reset(self, key: str | None = None) -> None:
        """清空某个键（或全部）。管理端的「解除限流」按钮就是它。"""
        ...

    def keys(self) -> tuple[str, ...]:
        """当前有状态的键。用于管理端展示「谁在被限」。"""
        ...


class MemoryBucketStore:
    """单机内存桶。

    线程安全靠一把锁：判定发生在 ASGI 协程里，但 ``RateLimiter`` 也可能被同步代码调用
    （后台任务、定时作业），只用 ``asyncio.Lock`` 挡不住后者。
    """

    __slots__ = ("_buckets", "_lock")

    def __init__(self) -> None:
        #: key -> (剩余令牌, 上次补充时间)
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def take(
        self, key: str, limit: RateLimit, *, cost: float, now: float
    ) -> tuple[bool, float, float]:
        with self._lock:
            tokens, last = self._buckets.get(key, (float(limit.capacity), now))
            tokens = self._refill(tokens, last, now, limit)

            if tokens + _EPSILON < cost:
                deficit = cost - tokens
                retry_after = deficit / limit.refill_per_second
                # 存回去时不把 tokens 截断到 0：负数会让「补充」算得更慢，
                # 而正确语义是「欠的额度只影响这一次的 retry_after」。
                self._buckets[key] = (tokens, now)
                return False, tokens, retry_after

            remaining = tokens - cost
            self._buckets[key] = (remaining, now)
            return True, remaining, 0.0

    def peek(self, key: str, limit: RateLimit, *, now: float) -> float:
        with self._lock:
            tokens, last = self._buckets.get(key, (float(limit.capacity), now))
            return self._refill(tokens, last, now, limit)

    def reset(self, key: str | None = None) -> None:
        with self._lock:
            if key is None:
                self._buckets.clear()
            else:
                self._buckets.pop(key, None)

    def keys(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._buckets))

    @staticmethod
    def _refill(tokens: float, last: float, now: float, limit: RateLimit) -> float:
        """按流逝时间补令牌，上限是桶容量。

        ``max(0.0, now - last)`` 是必须的：注入的时钟可能被测试往回拨，
        负数流逝时间会让令牌**减少**，表现成「时钟校准后额度凭空消失」。
        """
        elapsed = max(0.0, now - last)
        return min(float(limit.capacity), tokens + elapsed * limit.refill_per_second)
