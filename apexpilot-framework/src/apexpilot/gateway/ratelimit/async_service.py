"""限流判定（异步）：规则选择与键计算继承同步版，只把存储 IO 换成 ``await``。

语义与 :class:`RateLimitService` 逐条相同——同一批调用，两套服务必须给出相同结果，
否则宿主从同步入口换到异步入口就会悄悄改变限流行为。因此规则选择、键的纪律都在
:class:`~.service._RuleBook` 里只写一份，这里只负责「异步地扣桶」。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence

from ...kernel.policy import Principal
from .async_stores import AsyncBucketStore, AsyncMemoryBucketStore
from .models import RateDecision, RateLimit, RateRule, RateStats
from .service import _rate_limited, _RuleBook

__all__ = ("AsyncRateLimitService",)


class AsyncRateLimitService(_RuleBook):
    """限流判定入口（异步）。

    :param store: 计数存储，默认单机内存；多实例部署换成共享存储实现。
    :param clock: 时钟。单机用 ``time.monotonic``；**多实例共用存储时必须换
        ``time.time``**，见 ``RateLimitService`` 的同名参数。
    """

    __slots__ = ("_allowed", "_clock", "_denied", "_lock", "_store")

    def __init__(
        self,
        *,
        default: RateLimit | None = None,
        rules: Sequence[RateRule] = (),
        store: AsyncBucketStore | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        super().__init__(default=default, rules=rules)
        self._store: AsyncBucketStore = (
            store if store is not None else AsyncMemoryBucketStore()
        )
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._allowed = 0
        self._denied = 0
        # 计数只在事件循环里读写，用 asyncio.Lock 而非线程锁
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ 判定
    async def check(
        self,
        principal: Principal | None = None,
        *,
        ip: str = "",
        tenant: str | None = None,
        route: str = "",
        method: str = "",
        cost: float | None = None,
    ) -> RateDecision:
        """判一次并扣令牌。超限抛 ``RateLimitedError``（与同步版一致）。"""
        decision = await self.would_allow(
            principal, ip=ip, tenant=tenant, route=route, method=method, cost=cost
        )
        if not decision.allowed:
            raise _rate_limited(decision.key, decision.retry_after)
        return decision

    async def would_allow(
        self,
        principal: Principal | None = None,
        *,
        ip: str = "",
        tenant: str | None = None,
        route: str = "",
        method: str = "",
        cost: float | None = None,
    ) -> RateDecision:
        """同上但不抛异常。没配规则 = 放行（返回合法决策，调用方不必多写分支）。"""
        rule = self.rule_for(route, method)
        if rule is None:
            return RateDecision(allowed=True, key="", rule="none", remaining=float("inf"))
        key = self.key_for(principal, ip=ip, tenant=tenant, rule=rule, route=route)
        return await self.consume(key, rule=rule, cost=cost)

    async def consume(
        self, key: str, *, rule: RateRule | None = None, cost: float | None = None
    ) -> RateDecision:
        """按已算好的键扣令牌。"""
        effective = rule if rule is not None else self._fallback_rule()
        amount = effective.cost if cost is None else cost
        if amount <= 0:
            raise ValueError(f"cost 必须为正数，当前为 {amount!r}")

        allowed, remaining, retry_after = await self._store.take(
            key, effective.limit, cost=amount, now=self._clock()
        )
        async with self._lock:
            if allowed:
                self._allowed += 1
            else:
                self._denied += 1

        return RateDecision(
            allowed=allowed,
            key=key,
            rule=effective.name,
            remaining=remaining,
            retry_after=retry_after,
            capacity=effective.limit.capacity,
        )

    async def remaining(self, key: str, *, rule: RateRule | None = None) -> float:
        effective = rule if rule is not None else self._fallback_rule()
        return await self._store.peek(key, effective.limit, now=self._clock())

    # ------------------------------------------------------------------ 管理
    async def stats(self) -> RateStats:
        """计数快照 + 当前桶数。管理端「限流状态」面板直接读它。"""
        async with self._lock:
            allowed, denied = self._allowed, self._denied
        keys = await self._store.keys() if hasattr(self._store, "keys") else ()
        return RateStats(
            allowed=allowed, denied=denied, buckets=len(keys), rules=self._rule_names()
        )

    async def reset(self, key: str | None = None) -> None:
        """解除限流。``key=None`` 清全部。"""
        await self._store.reset(key)
        async with self._lock:
            self._allowed = 0
            self._denied = 0

    async def keys(self) -> tuple[str, ...]:
        return await self._store.keys() if hasattr(self._store, "keys") else ()

    def __repr__(self) -> str:
        return (
            f"AsyncRateLimitService(rules={len(self._rules)}, "
            f"default={'none' if self._default is None else self._default.capacity})"
        )
