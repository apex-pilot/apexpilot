"""``kernel.signed_url``：签发、校验、参数夹取、用途隔离。

重点锁三件容易出事的事：TTL 被前端传成超长、空主体等于给所有人签、密钥派生
换配方等于作废所有在途 URL。
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest

from apexpilot.kernel.signed_url import SignedUrlPolicy, UrlSigner

KEY = b"0123456789abcdef0123456789abcdef"


def _signer(now: float = 1_000_000.0, **policy_kwargs) -> UrlSigner:
    return UrlSigner(KEY, policy=SignedUrlPolicy(**policy_kwargs), clock=lambda: now)


def _query(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


# ── 签发 ───────────────────────────────────────────────────────────────────

def test_sign_appends_three_params_and_verifies():
    signer = _signer()
    url = signer.sign("/api/media-assets/1/file", "u1")
    params = _query(url)
    assert params["user_id"] == "u1"
    assert int(params["expires"]) == 1_000_000 + 300
    assert signer.verify("/api/media-assets/1/file", "u1", params["expires"], params["sig"]) is True


def test_sign_preserves_existing_query():
    signer = _signer()
    url = signer.sign("/file?download=1", "u1")
    params = _query(url)
    assert params["download"] == "1" and "sig" in params


def test_ttl_is_clamped_to_policy_bounds():
    signer = _signer(default_ttl=300, min_ttl=60, max_ttl=600)
    assert int(_query(signer.sign("/x", "u1", ttl=99999))["expires"]) == 1_000_000 + 600
    assert int(_query(signer.sign("/x", "u1", ttl=1))["expires"]) == 1_000_000 + 60


def test_sign_requires_subject():
    signer = _signer()
    with pytest.raises(ValueError):
        signer.sign("/x", "")
    with pytest.raises(ValueError):
        signer.sign("", "u1")


# ── 校验 ───────────────────────────────────────────────────────────────────

def test_verify_rejects_other_subject_path_or_expiry():
    signer = _signer()
    params = _query(signer.sign("/a", "u1"))
    assert signer.verify("/b", "u1", params["expires"], params["sig"]) is False
    assert signer.verify("/a", "u2", params["expires"], params["sig"]) is False
    assert signer.verify("/a", "u1", str(int(params["expires"]) + 1), params["sig"]) is False


def test_verify_rejects_expired():
    signer = _signer()
    params = _query(signer.sign("/a", "u1", ttl=60))
    later = UrlSigner(KEY, clock=lambda: 1_000_000 + 120)
    assert later.verify("/a", "u1", params["expires"], params["sig"]) is False


def test_verify_rejects_malformed_inputs_without_raising():
    signer = _signer()
    assert signer.verify("/a", "u1", "not-a-number", "x") is False
    assert signer.verify("/a", "u1", "1000060", "") is False
    assert signer.verify("/a", "u1", "1000060", None) is False
    assert signer.verify("/a", "u1", "1000060", "short") is False


def test_verify_uses_constant_time_compare():
    """签名比较走 ``hmac.compare_digest``：同长度但不同内容必须不通过。"""
    signer = _signer()
    params = _query(signer.sign("/a", "u1"))
    tampered = ("0" if params["sig"][0] != "0" else "1") + params["sig"][1:]
    assert signer.verify("/a", "u1", params["expires"], tampered) is False


# ── 派生与配置 ─────────────────────────────────────────────────────────────

def test_from_secret_is_deterministic_and_salt_separates_purposes():
    a = UrlSigner.from_secret("jwt-secret", salt=b"apexpilot:signed-url:v1")
    b = UrlSigner.from_secret("jwt-secret", salt=b"apexpilot:signed-url:v1")
    other = UrlSigner.from_secret("jwt-secret", salt=b"apexpilot:other:v1")
    url = a.sign("/x", "u1")
    params = _query(url)
    assert b.verify("/x", "u1", params["expires"], params["sig"]) is True
    assert other.verify("/x", "u1", params["expires"], params["sig"]) is False


def test_from_secret_rejects_empty_inputs():
    with pytest.raises(ValueError):
        UrlSigner.from_secret("", salt=b"s")
    with pytest.raises(ValueError):
        UrlSigner.from_secret("s", salt=b"")
    with pytest.raises(ValueError):
        UrlSigner.from_secret("s", salt=b"s", iterations=0)


def test_empty_key_is_rejected():
    with pytest.raises(ValueError):
        UrlSigner(b"")


def test_policy_rejects_inconsistent_ttls():
    with pytest.raises(ValueError):
        SignedUrlPolicy(min_ttl=100, max_ttl=10)
    with pytest.raises(ValueError):
        SignedUrlPolicy(default_ttl=9999, max_ttl=10)
    with pytest.raises(ValueError):
        SignedUrlPolicy(subject_param="")


def test_custom_param_names():
    signer = _signer(subject_param="uid", expires_param="exp", signature_param="s")
    params = _query(signer.sign("/x", "u1"))
    assert set(params) == {"uid", "exp", "s"}
    assert signer.verify("/x", "u1", params["exp"], params["s"]) is True


def test_sign_query_returns_only_query_and_matches_sign():
    signer = _signer()
    query = signer.sign_query("/x", "u1", ttl=120)
    assert query.startswith("user_id=u1&")
    assert signer.sign("/x", "u1", ttl=120).endswith(query)
    params = _query("?" + query)
    assert signer.verify("/x", "u1", params["expires"], params["sig"]) is True


def test_sign_query_can_scope_to_non_path_value():
    """子域名代理场景：被签的是项目 id，不是路径。"""
    signer = _signer()
    params = _query("?" + signer.sign_query("proj-1", "u1"))
    assert signer.verify("proj-1", "u1", params["expires"], params["sig"]) is True
    assert signer.verify("/x", "u1", params["expires"], params["sig"]) is False
