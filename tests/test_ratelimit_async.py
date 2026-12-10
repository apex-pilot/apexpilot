"""限流的异步服务与存储。

重点不是「能不能 await」，而是三件事：

- **语义与同步版逐条一致**：宿主从同步入口换到异步入口，不该悄悄改变限流行为；
- **扣桶是原子的**：并发请求抢同一个桶，放行数必须恰好等于容量（读—改—写实现会多放）；
- **时钟可注入**：补充速率类断言不能依赖真实时间，否则是 flaky 测试。
"""

from __future__ import annotations

import asyncio

import pytest

from apexpilot.gateway.auth.errors import RateLimitedError
from apexpilot.gateway.ratelimit import (
    AsyncBucketStore,
    AsyncMemoryBucketStore,
    AsyncRateLimitService,
    RateLimit,
    RateLimitService,
    RateRule,
)
from apexpilot.kernel.policy import Principal


class Clock:
    """可手动推进的时钟。"""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


_RULES = (
    RateRule(
        name="login",
        limit=RateLimit(capacity=5, refill_per_second=1.0),
        routes=("/api/auth/login",),
        key="ip",
    ),
    RateRule(
        name="chat",
        limit=RateLimit(capacity=60, refill_per_second=1.0),
        routes=("/api/chat",),
    ),
)


def _sync(**kwargs: object) -> tuple[RateLimitService, Clock]:
    clock = Clock()
    return RateLimitService(clock=clock, **kwargs), clock  # type: ignore[arg-type]


def _async(**kwargs: object) -> tuple[AsyncRateLimitService, Clock]:
    clock = Clock()
    return AsyncRateLimitService(clock=clock, **kwargs), clock  # type: ignore[arg-type]


async def test_async_service_agrees_with_sync_service() -> None:
    """同一批调用，两套服务给出相同的放行/拒绝序列与规则名。"""
    batch = [
        ("/api/auth/login", "1.1.1.1", None),
        ("/api/auth/login", "1.1.1.1", None),
        ("/api/chat", "2.2.2.2", "u1"),
        ("/api/other", "3.3.3.3", "u2"),
    ]
    sync_service, _ = _sync(rules=_RULES, default=RateLimit(capacity=2, refill_per_second=1.0))
    async_service, _ = _async(rules=_RULES, default=RateLimit(capacity=2, refill_per_second=1.0))

    for route, ip, subject in batch:
        principal = Principal(subject_id=subject) if subject else None
        expected = sync_service.would_allow(principal, ip=ip, route=route)
        actual = await async_service.would_allow(principal, ip=ip, route=route)
        assert (actual.allowed, actual.rule, actual.key) == (
            expected.allowed,
            expected.rule,
            expected.key,
        )


async def test_concurrent_take_lets_exactly_capacity_through() -> None:
    """并发抢桶：放行数恰好等于容量，不多不少。"""
    store = AsyncMemoryBucketStore()
    # 全部请求都用 now=0.0：流逝时间为 0，桶不会补充，等价于「同一个瞬间抢桶」
    limit = RateLimit(capacity=5, refill_per_second=1.0)

    results = await asyncio.gather(
        *(store.take("k", limit, cost=1.0, now=0.0) for _ in range(20))
    )
    allowed = [item for item in results if item[0]]

    assert len(allowed) == 5
    assert all(item[2] == 0.0 for item in allowed)  # 放行的不需要 retry_after


async def test_denied_carries_retry_after() -> None:
    store = AsyncMemoryBucketStore()
    limit = RateLimit(capacity=1, refill_per_second=0.5)

    assert (await store.take("k", limit, cost=1.0, now=0.0))[0] is True
    allowed, remaining, retry_after = await store.take("k", limit, cost=1.0, now=0.0)

    assert allowed is False
    assert remaining == 0.0
    assert retry_after == pytest.approx(2.0)  # 缺 1 个令牌 / 每秒 0.5 个


async def test_refill_follows_injected_clock() -> None:
    store = AsyncMemoryBucketStore()
    limit = RateLimit(capacity=2, refill_per_second=1.0)
    await store.take("k", limit, cost=2.0, now=0.0)

    assert await store.peek("k", limit, now=0.0) == 0.0
    assert await store.peek("k", limit, now=1.0) == pytest.approx(1.0)
    assert await store.peek("k", limit, now=99.0) == 2.0  # 不超过容量


async def test_check_raises_when_over_limit() -> None:
    service, _ = _async(default=RateLimit(capacity=1, refill_per_second=1.0))
    await service.check(Principal(subject_id="u1"), route="/api/x")

    with pytest.raises(RateLimitedError):
        await service.check(Principal(subject_id="u1"), route="/api/x")


async def test_no_rules_and_no_default_means_no_limit() -> None:
    """不配置就不限流，而不是给一个「看起来很安全」的默认值。"""
    service, _ = _async()
    decision = await service.would_allow(Principal(subject_id="u1"), route="/api/x")

    assert decision.allowed is True
    assert decision.rule == "none"


async def test_reset_keys_and_stats() -> None:
    service, _ = _async(default=RateLimit(capacity=3, refill_per_second=1.0))
    await service.check(Principal(subject_id="u1"), route="/api/x")

    assert await service.keys() == ("sub:u1",)
    stats = await service.stats()
    assert (stats.allowed, stats.denied, stats.buckets) == (1, 0, 1)

    await service.reset()
    assert await service.keys() == ()
    assert (await service.stats()).allowed == 0


async def test_ip_key_is_used_when_anonymous() -> None:
    """没有身份就退化到 IP——匿名请求不该共用一把桶。"""
    service, _ = _async(default=RateLimit(capacity=1, refill_per_second=1.0))
    first = await service.would_allow(None, ip="1.1.1.1", route="/api/x")
    second = await service.would_allow(None, ip="1.1.1.1", route="/api/x")
    other = await service.would_allow(None, ip="2.2.2.2", route="/api/x")

    assert first.key == "ip:1.1.1.1"
    assert second.allowed is False
    assert other.allowed is True


def test_async_store_protocol_shape() -> None:
    """协议方法名与签名对齐（宿主按它实现 Redis 版）。"""
    store: AsyncBucketStore = AsyncMemoryBucketStore()
    for name in ("take", "peek", "reset", "keys"):
        assert callable(getattr(store, name))
