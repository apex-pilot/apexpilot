"""认证网关的异步入口。

重点不是「能不能 await」，而是四条顺序与口径约定必须和同步版一致（否则宿主从同步
换到异步会悄悄改变安全语义）：

1. **没带凭证也要先过 IP 限流**，再报错——否则匿名请求能把验签 CPU 打满；
2. **验签失败也计入 IP 桶**——爆破的典型特征；
3. **限流键取 sub 不取 token**——刷新凭证不能重置额度；
4. 匿名身份不能通过 scope 判定。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from apexpilot.gateway.auth import (
    AsyncAuthGateway,
    AuthGateway,
    Claims,
    InvalidTokenError,
    MissingCredentialError,
    RateLimit,
    RateLimitedError,
    TokenVerifier,
)
from apexpilot.gateway.auth.errors import InsufficientScopeError
from apexpilot.kernel.policy import Principal


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class AsyncVerifier:
    """按 token → 声明表校验；未知 token 抛 InvalidTokenError（模拟验签失败）。"""

    def __init__(self, table: dict[str, Claims]) -> None:
        self.table = table
        self.calls = 0

    async def verify(self, token: str) -> Claims:
        self.calls += 1
        if token not in self.table:
            raise InvalidTokenError("签名不匹配")
        return self.table[token]


class SyncVerifier:
    def __init__(self, table: dict[str, Claims]) -> None:
        self.table = table

    def verify(self, token: str) -> Claims:
        if token not in self.table:
            raise InvalidTokenError("签名不匹配")
        return self.table[token]


def _claims(subject: str, *, tenant: str | None = None, scopes: tuple[str, ...] = ()) -> Claims:
    return Claims(subject_id=subject, tenant_id=tenant, scopes=frozenset(scopes))


async def test_verifies_and_returns_principal() -> None:
    verifier = AsyncVerifier({"t1": _claims("u1", tenant="t-a", scopes=("chat",))})
    gateway = AsyncAuthGateway(verifier)

    principal = await gateway.authenticate("t1", ip="1.1.1.1")

    assert principal.subject_id == "u1"
    assert principal.tenant_id == "t-a"
    assert principal.has_scope("chat")
    assert verifier.calls == 1


async def test_missing_credential_still_burns_ip_budget() -> None:
    """没带凭证时也要先扣 IP 额度，超额后报限流而不是一直报「没凭证」。"""
    verifier = AsyncVerifier({})
    gateway = AsyncAuthGateway(verifier, rate_limit=RateLimit(capacity=1, refill_per_second=1.0))

    with pytest.raises(MissingCredentialError):
        await gateway.authenticate(None, ip="1.1.1.1")

    with pytest.raises(RateLimitedError):
        await gateway.authenticate(None, ip="1.1.1.1")

    assert verifier.calls == 0  # 根本没到验签


async def test_invalid_token_burns_ip_budget_too() -> None:
    """验签失败按 IP 计：爆破连试两次就会被挡。"""
    gateway = AsyncAuthGateway(
        AsyncVerifier({}), rate_limit=RateLimit(capacity=1, refill_per_second=1.0)
    )

    with pytest.raises(InvalidTokenError):
        await gateway.authenticate("bad", ip="2.2.2.2")

    with pytest.raises(RateLimitedError):
        await gateway.authenticate("bad", ip="2.2.2.2")


async def test_rate_limit_keys_on_subject_not_token() -> None:
    """同一主体换一个 token 仍然共用一把桶——刷新凭证不能重置额度。"""
    verifier = AsyncVerifier({"t1": _claims("u1"), "t2": _claims("u1")})
    gateway = AsyncAuthGateway(verifier, rate_limit=RateLimit(capacity=1, refill_per_second=1.0))

    await gateway.authenticate("t1", ip="3.3.3.3")

    with pytest.raises(RateLimitedError):
        await gateway.authenticate("t2", ip="3.3.3.3")


async def test_optional_returns_anonymous_but_still_limits_ip() -> None:
    gateway = AsyncAuthGateway(
        AsyncVerifier({}), rate_limit=RateLimit(capacity=1, refill_per_second=1.0)
    )

    principal = await gateway.authenticate_optional(None, ip="4.4.4.4")
    assert principal.is_anonymous is True

    with pytest.raises(RateLimitedError):
        await gateway.authenticate_optional(None, ip="4.4.4.4")


async def test_require_scope_rejects_anonymous_and_missing_scope() -> None:
    gateway = AsyncAuthGateway(AsyncVerifier({}))
    anonymous = Principal(subject_id="anonymous:1.1.1.1", is_anonymous=True)
    limited = Principal(subject_id="u1", scopes=frozenset({"chat"}))

    with pytest.raises(InsufficientScopeError):
        gateway.require_scope(anonymous, "chat")
    with pytest.raises(InsufficientScopeError):
        gateway.require_scope(limited, "admin")

    gateway.require_scope(limited, "chat")  # 有 scope 不抛


async def test_rate_key_prefers_subject() -> None:
    gateway = AsyncAuthGateway(AsyncVerifier({}))
    assert gateway.rate_key(Principal(subject_id="u1")) == "sub:u1"
    assert gateway.rate_key(None, ip="5.5.5.5") == "ip:5.5.5.5"
    anonymous = Principal(subject_id="anonymous:x", is_anonymous=True)
    assert gateway.rate_key(anonymous, ip="5.5.5.5") == "ip:5.5.5.5"


async def test_async_gateway_agrees_with_sync_gateway() -> None:
    """同一批调用，同步与异步网关给出相同身份与相同限流结论。"""
    table = {"t1": _claims("u1", tenant="x", scopes=("chat",))}
    limit = RateLimit(capacity=2, refill_per_second=1.0)
    sync_gateway = AuthGateway(SyncVerifier(table), rate_limit=limit)
    async_gateway = AsyncAuthGateway(AsyncVerifier(table), rate_limit=limit)

    for _ in range(2):
        sync_principal = sync_gateway.authenticate("t1", ip="6.6.6.6")
        async_principal = await async_gateway.authenticate("t1", ip="6.6.6.6")
        assert (async_principal.subject_id, async_principal.tenant_id) == (
            sync_principal.subject_id,
            sync_principal.tenant_id,
        )

    with pytest.raises(RateLimitedError):
        sync_gateway.authenticate("t1", ip="6.6.6.6")
    with pytest.raises(RateLimitedError):
        await async_gateway.authenticate("t1", ip="6.6.6.6")


def test_verifier_protocols_are_runtime_checkable() -> None:
    """宿主照着 Protocol 实现即可，不需要继承。"""
    assert isinstance(SyncVerifier({}), TokenVerifier)


async def test_authenticate_claims_exposes_verifier_claims() -> None:
    """``authenticate_claims`` 把验签结果一并返回——宿主因此不必为了拿 User 再验一次。"""

    @dataclass(frozen=True)
    class HostClaims(Claims):
        user: Any = None

    class Verifier:
        async def verify(self, token: str) -> Claims:
            return HostClaims(subject_id="u1", user={"id": "u1", "username": "alice"})

    gateway = AsyncAuthGateway(Verifier())
    claims, principal = await gateway.authenticate_claims("t", ip="7.7.7.7")

    assert isinstance(claims, HostClaims)
    assert claims.user == {"id": "u1", "username": "alice"}
    assert principal.subject_id == "u1"
