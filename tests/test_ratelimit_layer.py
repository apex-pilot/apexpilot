"""限流接入层的行为。

重点不是「桶能扣令牌」（那是数学），而是四条容易写错、写错了也不报错的约定：

1. 键必须按**身份**算，不能按凭证算——否则刷新 token 就重置额度；
2. 路由匹配必须是**段边界**，``/api`` 不能吃掉 ``/apiv2``；
3. 多规则必须**最长前缀优先**，否则给某个前缀单独限流永远不会生效；
4. 拒绝时必须给 ``retry_after``，否则客户端只能盲目重试。
"""

from __future__ import annotations

import pytest

from apexpilot.gateway.auth.errors import AuthError, RateLimitedError
from apexpilot.gateway.ratelimit import (
    MemoryBucketStore,
    RateDecision,
    RateLimit,
    RateLimitService,
    RateRule,
)
from apexpilot.kernel.policy import Principal


class Clock:
    """可手动推进的时钟。用真实时间会让「补充速率」这类断言变成 flaky 测试。"""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _service(**kwargs: object) -> tuple[RateLimitService, Clock]:
    clock = Clock()
    return RateLimitService(clock=clock, **kwargs), clock  # type: ignore[arg-type]


# ---------------------------------------------------------------- 基本额度
def test_allows_up_to_capacity_then_refuses() -> None:
    service, clock = _service(default=RateLimit(capacity=3, refill_per_second=0.001))

    for _ in range(3):
        assert service.would_allow(route="/x").allowed is True

    denied = service.would_allow(route="/x")
    assert denied.allowed is False
    # 每拒绝一次只消耗「欠的额度」，桶不该继续往负无穷走
    assert denied.remaining >= 0.0
    clock.advance(0)
    assert service.remaining(service.key_for(route="/x")) >= 0.0


def test_refill_restores_tokens_over_time() -> None:
    service, clock = _service(default=RateLimit(capacity=1, refill_per_second=0.5))
    assert service.would_allow(route="/x").allowed is True
    assert service.would_allow(route="/x").allowed is False

    clock.advance(2.0)  # 0.5/s * 2s = 1 个令牌，正好够一次
    assert service.would_allow(route="/x").allowed is True


def test_retry_after_tells_client_when_to_come_back() -> None:
    service, clock = _service(default=RateLimit(capacity=1, refill_per_second=2.0))
    service.would_allow(route="/x")
    denied = service.would_allow(route="/x")

    assert denied.allowed is False
    assert denied.retry_after == pytest.approx(0.5)  # 差 1 个令牌 / 2 个每秒
    assert denied.headers()["retry-after"] == "0.50"
    clock.advance(0.5)
    assert service.would_allow(route="/x").allowed is True


def test_clock_going_backwards_does_not_drain_the_bucket() -> None:
    service, clock = _service(default=RateLimit(capacity=2, refill_per_second=1.0))
    service.would_allow(route="/x")
    clock.advance(-10.0)  # 系统时钟被校准回去
    assert service.would_allow(route="/x").allowed is True


def test_cost_greater_than_one_charges_more() -> None:
    service, _ = _service(default=RateLimit(capacity=4, refill_per_second=0.001))
    expensive = service.would_allow(route="/x", cost=3)
    assert expensive.allowed is True
    assert expensive.remaining == pytest.approx(1.0)
    assert service.would_allow(route="/x", cost=3).allowed is False


# ---------------------------------------------------------------- 规则选择
def test_longest_prefix_wins() -> None:
    service, _ = _service(
        default=RateLimit(capacity=100, refill_per_second=1.0),
        rules=(
            RateRule(name="api", limit=RateLimit(capacity=10), routes=("/api",)),
            RateRule(name="admin", limit=RateLimit(capacity=1), routes=("/api/admin",)),
        ),
    )
    assert service.rule_for("/api/admin/users") is not None
    assert service.rule_for("/api/admin/users").name == "admin"  # type: ignore[union-attr]
    assert service.rule_for("/api/users").name == "api"  # type: ignore[union-attr]
    assert service.rule_for("/other").name == "default"  # type: ignore[union-attr]


def test_route_prefix_respects_segment_boundary() -> None:
    """``/api`` 不能匹配 ``/apiv2``：否则给 /api 限流会顺手挟持整个 /apiv2。"""
    rule = RateRule(name="api", limit=RateLimit(capacity=1), routes=("/api",))
    assert rule.matches("/api") is True
    assert rule.matches("/api/") is True
    assert rule.matches("/api/users") is True
    assert rule.matches("/apiv2/users") is False


def test_rule_can_key_by_tenant() -> None:
    service, _ = _service(
        rules=(RateRule(name="t", limit=RateLimit(capacity=1), key="tenant", routes=("/x",)),)
    )
    alice = Principal(subject_id="u1", tenant_id="t-alice")
    bob = Principal(subject_id="u2", tenant_id="t-bob")

    assert service.would_allow(alice, route="/x").key == "tenant:t-alice"
    # 不同租户互不影响：alice 用完不该让 bob 被限
    assert service.would_allow(bob, route="/x").allowed is True
    assert service.would_allow(alice, route="/x").allowed is False


def test_tenant_rule_without_tenant_falls_back_to_subject() -> None:
    """缺租户时退化为身份键，而不是把所有人塞进同一个桶。"""
    service, _ = _service(
        rules=(RateRule(name="t", limit=RateLimit(capacity=1), key="tenant", routes=("/x",)),)
    )
    first = service.would_allow(Principal(subject_id="u1"), route="/x")
    second = service.would_allow(Principal(subject_id="u2"), route="/x")

    assert first.key == "sub:u1"
    assert second.allowed is True


def test_key_by_route_and_ip() -> None:
    service, _ = _service(
        rules=(
            RateRule(name="r", limit=RateLimit(capacity=5), key="route", routes=("/a",)),
            RateRule(name="i", limit=RateLimit(capacity=5), key="ip", routes=("/b",)),
        )
    )
    assert service.would_allow(route="/a/x").key == "route:/a/x"
    assert service.would_allow(ip="1.2.3.4", route="/b").key == "ip:1.2.3.4"


def test_anonymous_principal_keys_by_ip() -> None:
    service, _ = _service(default=RateLimit(capacity=5))
    anon = Principal(subject_id="anonymous:1.2.3.4", is_anonymous=True)
    assert service.would_allow(anon, ip="1.2.3.4", route="/x").key == "ip:1.2.3.4"


# ---------------------------------------------------------------- 未配置
def test_no_rules_means_unlimited_not_denied() -> None:
    """不配置就不限流：返回合法放行决策，调用方不必多写一个分支。"""
    service, _ = _service()
    decision = service.would_allow(route="/x")
    assert isinstance(decision, RateDecision)
    assert decision.allowed is True
    assert decision.rule == "none"


def test_check_raises_the_auth_error_subclass() -> None:
    """拒绝要抛 AuthError 子类：HTTP 层据此走 429 而不是当内部错误打堆栈。"""
    service, _ = _service(default=RateLimit(capacity=1, refill_per_second=0.001))
    service.check(route="/x")
    with pytest.raises(RateLimitedError) as caught:
        service.check(route="/x")
    assert isinstance(caught.value, AuthError)
    assert caught.value.code == "rate_limited"
    assert caught.value.retry_after > 0


# ---------------------------------------------------------------- 可替换存储
def test_custom_store_is_used_instead_of_memory() -> None:
    """换存储不动调用方——这是「独立接入层」的意义所在。"""

    class CountingStore(MemoryBucketStore):
        def __init__(self) -> None:
            super().__init__()
            self.takes = 0

        def take(self, key, limit, *, cost, now):  # type: ignore[no-untyped-def]
            self.takes += 1
            return super().take(key, limit, cost=cost, now=now)

    store = CountingStore()
    service, _ = _service(default=RateLimit(capacity=2), store=store)
    service.would_allow(route="/x")
    service.would_allow(route="/x")
    assert store.takes == 2


def test_stats_and_reset_support_management_ops() -> None:
    service, _ = _service(default=RateLimit(capacity=1, refill_per_second=0.001))
    service.would_allow(route="/x")  # 放行
    service.would_allow(route="/x")  # 拒绝

    stats = service.stats()
    assert stats.allowed == 1
    assert stats.denied == 1
    assert stats.buckets == 1
    assert "default" in stats.rules
    assert stats.as_dict()["denied"] == 1

    assert service.keys() == ("ip:unknown",)  # 匿名请求按 IP 分桶

    service.reset()  # 运维应急阀：清空所有桶
    assert service.keys() == ()
    assert service.would_allow(route="/x").allowed is True


# ---------------------------------------------------------------- 兼容
def test_legacy_ratelimiter_is_the_same_implementation() -> None:
    """老路径与老 API 必须仍然可用：``RateLimiter(limit).allow(key)`` 会抛异常。"""
    from apexpilot.gateway.auth import RateLimiter as Legacy
    from apexpilot.gateway.ratelimit import RateLimiter as New

    assert Legacy is New

    clock = Clock()
    limiter = Legacy(RateLimit(capacity=1, refill_per_second=0.001), clock=clock)
    limiter.allow("sub:u1")
    assert limiter.remaining("sub:u1") == pytest.approx(0.0)
    with pytest.raises(RateLimitedError):
        limiter.allow("sub:u1")
    limiter.reset("sub:u1")
    limiter.allow("sub:u1")  # 清过之后又能放行
