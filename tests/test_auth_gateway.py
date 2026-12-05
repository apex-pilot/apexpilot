"""``gateway/auth`` 的验证。

重点在三处：``alg=none`` 必须拒绝、限流键必须取身份而不是凭证、空密钥必须拒绝启动。
这三条正好对应架构 §6.3 点名的历史缺陷。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

import pytest

from apexpilot.gateway.auth import (
    AuthGateway,
    ExpiredTokenError,
    HmacTokenVerifier,
    InsufficientScopeError,
    InvalidTokenError,
    MissingCredentialError,
    RateLimit,
    RateLimitedError,
    RateLimiter,
)

SECRET = "unit-test-secret-key-long-enough"


# ---------------------------------------------------------------- 构造令牌
def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def make_token(
    secret: str = SECRET,
    *,
    sub: str | None = "u1",
    tenant: str | None = None,
    scopes: Any = None,
    exp: float | None = None,
    nbf: float | None = None,
    alg: str = "HS256",
    extra: dict[str, Any] | None = None,
    signature: bytes | None = None,
) -> str:
    header = {"alg": alg, "typ": "JWT"}
    payload: dict[str, Any] = {}
    if sub is not None:
        payload["sub"] = sub
    if tenant is not None:
        payload["tenant"] = tenant
    if scopes is not None:
        payload["scope" if isinstance(scopes, str) else "scopes"] = scopes
    if exp is not None:
        payload["exp"] = exp
    if nbf is not None:
        payload["nbf"] = nbf
    if extra:
        payload.update(extra)

    head = _b64(json.dumps(header).encode())
    body = _b64(json.dumps(payload).encode())
    signing_input = f"{head}.{body}".encode("ascii")
    if signature is None:
        signature = hmac.new(secret.encode(), signing_input, hashlib.sha256).digest()
    return f"{head}.{body}.{_b64(signature)}"


# ---------------------------------------------------------------- 验签
def test_valid_token_yields_claims() -> None:
    verifier = HmacTokenVerifier(SECRET)
    token = make_token(tenant="acme", scopes="read write", exp=time.time() + 60)

    claims = verifier.verify(token)

    assert claims.subject_id == "u1"
    assert claims.tenant_id == "acme"
    assert claims.scopes == frozenset({"read", "write"})


def test_scopes_array_form_is_supported() -> None:
    claims = HmacTokenVerifier(SECRET).verify(make_token(scopes=["a", "b"]))

    assert claims.scopes == frozenset({"a", "b"})


def test_expired_token_has_its_own_error() -> None:
    """过期必须是独立类型：客户端据此刷新，而签名错则应该直接报错。"""
    token = make_token(exp=time.time() - 10)

    with pytest.raises(ExpiredTokenError, match="expired_token"):
        HmacTokenVerifier(SECRET).verify(token)


def test_leeway_tolerates_clock_skew() -> None:
    """分布式部署两边时钟不会完全一致，完全不宽限会误杀边缘令牌。"""
    token = make_token(exp=time.time() - 2)

    claims = HmacTokenVerifier(SECRET, leeway=10).verify(token)

    assert claims.subject_id == "u1"


def test_token_not_yet_valid_is_rejected() -> None:
    token = make_token(nbf=time.time() + 100)

    with pytest.raises(InvalidTokenError, match="尚未生效"):
        HmacTokenVerifier(SECRET).verify(token)


def test_bad_signature_is_rejected() -> None:
    token = make_token(signature=b"x" * 32)

    with pytest.raises(InvalidTokenError, match="签名"):
        HmacTokenVerifier(SECRET).verify(token)


def test_alg_none_is_rejected() -> None:
    """最经典的 JWT 漏洞：不校验 alg，任何人不签名就能伪造主体。"""
    forged = make_token(alg="none", signature=b"")

    with pytest.raises(InvalidTokenError, match="只接受 HS256"):
        HmacTokenVerifier(SECRET).verify(forged)


def test_other_algorithms_are_rejected() -> None:
    token = make_token(alg="RS256")

    with pytest.raises(InvalidTokenError, match="只接受 HS256"):
        HmacTokenVerifier(SECRET).verify(token)


def test_empty_secret_is_refused() -> None:
    """空密钥参与派生等于密钥公开——必须拒绝启动，而不是默默降级。"""
    for bad in ("", b""):
        with pytest.raises(ValueError, match="非空"):
            HmacTokenVerifier(bad)


def test_short_secret_is_refused() -> None:
    with pytest.raises(ValueError, match="16 字节"):
        HmacTokenVerifier("short")


def test_missing_subject_is_rejected() -> None:
    token = make_token(sub=None)

    with pytest.raises(InvalidTokenError, match="sub"):
        HmacTokenVerifier(SECRET).verify(token)


def test_malformed_token_is_rejected() -> None:
    verifier = HmacTokenVerifier(SECRET)

    for bad in ("", "not-a-jwt", "a.b"):
        with pytest.raises(InvalidTokenError):
            verifier.verify(bad)


def test_payload_must_be_json_object() -> None:
    head = _b64(json.dumps({"alg": "HS256"}).encode())
    body = _b64(b'"just a string"')
    sig = _b64(hmac.new(SECRET.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())

    with pytest.raises(InvalidTokenError, match="JSON 对象"):
        HmacTokenVerifier(SECRET).verify(f"{head}.{body}.{sig}")


# ---------------------------------------------------------------- 限流
def test_limiter_allows_up_to_capacity() -> None:
    limiter = RateLimiter(RateLimit(capacity=3, refill_per_second=0.001), clock=lambda: 0.0)

    for _ in range(3):
        limiter.allow("k")  # 不应抛

    with pytest.raises(RateLimitedError):
        limiter.allow("k")


def test_limiter_reports_retry_after() -> None:
    limiter = RateLimiter(RateLimit(capacity=1, refill_per_second=2.0), clock=lambda: 0.0)
    limiter.allow("k")

    with pytest.raises(RateLimitedError) as info:
        limiter.allow("k")

    # 差 1 个令牌、每秒补 2 个 → 0.5 秒
    assert info.value.retry_after == pytest.approx(0.5)


def test_limiter_refills_over_time() -> None:
    tick = [0.0]
    limiter = RateLimiter(RateLimit(capacity=1, refill_per_second=1.0), clock=lambda: tick[0])
    limiter.allow("k")

    tick[0] = 2.0
    limiter.allow("k")  # 补满了，应放行


def test_limiter_buckets_are_independent() -> None:
    limiter = RateLimiter(RateLimit(capacity=1, refill_per_second=0.001), clock=lambda: 0.0)
    limiter.allow("a")

    limiter.allow("b")  # b 有自己的桶


# ---------------------------------------------------------------- 网关
def test_gateway_returns_principal() -> None:
    gateway = AuthGateway(HmacTokenVerifier(SECRET))

    principal = gateway.authenticate(make_token(tenant="acme", scopes="chat"))

    assert principal.subject_id == "u1"
    assert principal.tenant_id == "acme"
    assert principal.has_scope("chat")
    assert principal.is_anonymous is False


def test_missing_token_raises_missing_credential() -> None:
    gateway = AuthGateway(HmacTokenVerifier(SECRET))

    for bad in (None, "", "   "):
        with pytest.raises(MissingCredentialError):
            gateway.authenticate(bad)


def test_expired_token_propagates_through_gateway() -> None:
    gateway = AuthGateway(HmacTokenVerifier(SECRET))

    with pytest.raises(ExpiredTokenError):
        gateway.authenticate(make_token(exp=time.time() - 5))


def test_refreshing_token_does_not_reset_quota() -> None:
    """架构 §6.3 的历史缺陷：限流键取 token 前缀，于是刷新一次就重置额度。

    这里用两个不同的 token（不同的 iat）模拟刷新，它们属于同一个 sub，
    应该共用同一个桶。
    """
    gateway = AuthGateway(
        HmacTokenVerifier(SECRET),
        rate_limit=RateLimit(capacity=2, refill_per_second=0.001),
        clock=lambda: 1000.0,
    )
    first = make_token(extra={"iat": 1})
    refreshed = make_token(extra={"iat": 2})

    gateway.authenticate(first)
    gateway.authenticate(first)

    with pytest.raises(RateLimitedError):
        gateway.authenticate(refreshed)


def test_different_subjects_have_separate_quotas() -> None:
    gateway = AuthGateway(
        HmacTokenVerifier(SECRET),
        rate_limit=RateLimit(capacity=1, refill_per_second=0.001),
        clock=lambda: 1000.0,
    )
    gateway.authenticate(make_token(sub="alice"))

    gateway.authenticate(make_token(sub="bob"))  # bob 有自己的额度


def test_invalid_token_costs_ip_quota() -> None:
    """验签失败按 IP 计数：那是爆破的典型特征，不限制等于开放离线猜解。"""
    gateway = AuthGateway(
        HmacTokenVerifier(SECRET),
        rate_limit=RateLimit(capacity=1, refill_per_second=0.001),
        clock=lambda: 1000.0,
    )

    with pytest.raises(InvalidTokenError):
        gateway.authenticate(make_token(signature=b"bad"), ip="1.2.3.4")

    # IP 额度已被第一次失败消耗
    with pytest.raises(RateLimitedError):
        gateway.authenticate(make_token(signature=b"bad"), ip="1.2.3.4")


def test_anonymous_requests_are_limited_by_ip() -> None:
    gateway = AuthGateway(
        HmacTokenVerifier(SECRET),
        rate_limit=RateLimit(capacity=1, refill_per_second=0.001),
        clock=lambda: 1000.0,
    )

    gateway.authenticate_optional(None, ip="1.2.3.4")

    with pytest.raises(RateLimitedError):
        gateway.authenticate_optional(None, ip="1.2.3.4")


def test_authenticate_optional_returns_anonymous_principal() -> None:
    gateway = AuthGateway(HmacTokenVerifier(SECRET))

    principal = gateway.authenticate_optional(None, ip="9.9.9.9")

    assert principal.is_anonymous is True
    assert "9.9.9.9" in principal.subject_id


def test_authenticate_optional_with_token_returns_real_identity() -> None:
    gateway = AuthGateway(HmacTokenVerifier(SECRET))

    principal = gateway.authenticate_optional(make_token(sub="alice"), ip="9.9.9.9")

    assert principal.subject_id == "alice"
    assert principal.is_anonymous is False


# ---------------------------------------------------------------- 授权
def test_require_scope_passes_when_held() -> None:
    gateway = AuthGateway(HmacTokenVerifier(SECRET))
    principal = gateway.authenticate(make_token(scopes="chat admin"))

    gateway.require_scope(principal, "admin")  # 不抛


def test_require_scope_rejects_when_missing() -> None:
    gateway = AuthGateway(HmacTokenVerifier(SECRET))
    principal = gateway.authenticate(make_token(scopes="chat"))

    with pytest.raises(InsufficientScopeError, match="forbidden"):
        gateway.require_scope(principal, "admin")


def test_require_scope_rejects_anonymous_even_with_empty_scopes() -> None:
    """匿名身份直接拒，不让它走进 scope 判定——那会催生「匿名可以访问 X」的规则。"""
    gateway = AuthGateway(HmacTokenVerifier(SECRET))
    principal = gateway.authenticate_optional(None)

    with pytest.raises(InsufficientScopeError):
        gateway.require_scope(principal, "chat")


# ---------------------------------------------------------------- 键的选择
def test_rate_key_prefers_subject_over_token() -> None:
    gateway = AuthGateway(HmacTokenVerifier(SECRET))
    principal = gateway.authenticate(make_token(sub="alice"))

    assert gateway.rate_key(principal) == "sub:alice"
    assert gateway.rate_key(None, ip="1.1.1.1") == "ip:1.1.1.1"


def test_gateway_requires_a_verifier() -> None:
    with pytest.raises(TypeError, match="verifier"):
        AuthGateway(None)  # type: ignore[arg-type]
