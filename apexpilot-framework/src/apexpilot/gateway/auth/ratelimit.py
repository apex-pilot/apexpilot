"""限流：令牌桶，键必须是**身份**而不是凭证。

架构 §6.3 点名的历史缺陷：旧代码用 ``f"user:{token[:16]}"`` 做限流键，
于是刷新一次 token 就能重置额度。键必须取 JWT 的 ``sub``；
没有身份时才退化为 IP。

单机内存实现：多实例部署需要共享计数（Redis 等），那属于 ``impl`` 的替换，
不在内核里做。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable

from .errors import RateLimitedError

__all__ = ("RateLimit", "RateLimiter")


@dataclass(frozen=True)
class RateLimit:
    """令牌桶参数。"""

    capacity: int = 60
    """桶容量：允许的突发量。"""

    refill_per_second: float = 1.0
    """稳态速率。``capacity / refill_per_second`` 即一次突发耗尽后的恢复时长。"""

    def __post_init__(self) -> None:
        if self.capacity < 1:
            raise ValueError(f"capacity 至少为 1，当前为 {self.capacity!r}")
        if self.refill_per_second <= 0:
            raise ValueError(f"refill_per_second 必须为正数，当前为 {self.refill_per_second!r}")


class RateLimiter:
    """按 key 分桶。key 由调用方决定（应为 ``sub:...`` 或 ``ip:...``）。"""

    __slots__ = ("_buckets", "_clock", "_limit", "_lock")

    def __init__(
        self, limit: RateLimit, *, clock: Callable[[], float] | None = None
    ) -> None:
        self._limit = limit
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        # key -> (剩余令牌, 上次补充时间)
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> None:
        """有额度则扣一个，否则抛 :class:`RateLimitedError`。"""
        with self._lock:
            now = self._clock()
            tokens, last = self._buckets.get(key, (float(self._limit.capacity), now))
            elapsed = max(0.0, now - last)
            tokens = min(
                float(self._limit.capacity), tokens + elapsed * self._limit.refill_per_second
            )

            if tokens < 1.0:
                deficit = 1.0 - tokens
                retry_after = deficit / self._limit.refill_per_second
                self._buckets[key] = (tokens, now)
                raise RateLimitedError(key, retry_after)

            self._buckets[key] = (tokens - 1.0, now)

    def remaining(self, key: str) -> float:
        """当前剩余额度（不扣减）。用于观测与响应头。"""
        with self._lock:
            tokens, last = self._buckets.get(key, (float(self._limit.capacity), self._clock()))
            elapsed = max(0.0, self._clock() - last)
        return min(
            float(self._limit.capacity), tokens + elapsed * self._limit.refill_per_second
        )

    def reset(self, key: str | None = None) -> None:
        with self._lock:
            if key is None:
                self._buckets.clear()
            else:
                self._buckets.pop(key, None)
