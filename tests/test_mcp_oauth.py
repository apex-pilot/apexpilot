"""MCP OAuth 2.1：PKCE、token 交换、自动刷新、与传输的接法。

重点守卫四件事：

1. PKCE 的 ``code_challenge`` 必须是 verifier 的 **S256** 摘要（写错则任何真实
   授权服务器都会拒绝，且错误信息只说你 challenge 不对）；
2. token 过期后 ``headers()`` 自动刷新，调用方无感；
3. **没有 refresh_token 时不许静默返回旧 token**——那会让调用方拿着过期凭证反复 401；
4. 授权服务器返回的 ``error`` 必须转成带 code 的 ``OAuthError``，不能被当成成功。
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
import urllib.parse

import pytest

from apexpilot.agentkit.mcp import OAuthClient, OAuthError, OAuthToken


def _client(transport=None, **kwargs) -> OAuthClient:
    base = {
        "client_id": "cid",
        "token_endpoint": "https://auth.example.com/token",
        "authorization_endpoint": "https://auth.example.com/authorize",
    }
    base.update(kwargs)
    return OAuthClient(**base, transport=transport)


def _token_response(**overrides):
    payload = {
        "access_token": "at-1",
        "token_type": "Bearer",
        "expires_in": 3600,
        "refresh_token": "rt-1",
        "scope": "mcp",
    }
    payload.update(overrides)
    return payload


def _recording_transport(response, calls=None):
    def transport(url, headers, body, timeout):
        if calls is not None:
            calls.append(
                {"url": url, "form": dict(urllib.parse.parse_qsl(body.decode()))}
            )
        return response if isinstance(response, dict) else response(url, headers, body, timeout)

    return transport


# ------------------------------------------------------------------ 构造校验


def test_requires_core_config() -> None:
    with pytest.raises(OAuthError, match="client_id"):
        OAuthClient(client_id="", token_endpoint="t", authorization_endpoint="a")
    with pytest.raises(OAuthError, match="token_endpoint"):
        OAuthClient(client_id="c", token_endpoint="", authorization_endpoint="a")
    with pytest.raises(OAuthError, match="timeout"):
        _client(timeout=0)


# ------------------------------------------------------------------ PKCE


def test_authorization_url_has_pkce_and_state() -> None:
    client = _client(scopes=["mcp", "read"])
    url, verifier = client.authorization_url(state="xyz")

    assert url.startswith("https://auth.example.com/authorize?")
    params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    assert params["response_type"] == "code"
    assert params["client_id"] == "cid"
    assert params["state"] == "xyz"
    assert params["code_challenge_method"] == "S256"
    assert params["scope"] == "mcp read"

    # challenge 必须是 verifier 的 S256
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    assert params["code_challenge"] == expected
    # verifier 长度必须落在 RFC 7636 的 43~128
    assert 43 <= len(verifier) <= 128


def test_generates_unique_state_when_not_given() -> None:
    c = _client()
    u1, _ = c.authorization_url()
    u2, _ = c.authorization_url()
    s1 = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(u1).query))["state"]
    s2 = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(u2).query))["state"]
    assert s1 != s2


def test_authorization_url_appends_to_existing_query() -> None:
    client = _client(authorization_endpoint="https://a.com/auth?tenant=1")
    url, _ = client.authorization_url()
    assert "?tenant=1&" in url


# ------------------------------------------------------------------ 换 token


async def test_exchange_uses_pending_verifier() -> None:
    calls: list[dict] = []
    client = _client(_recording_transport(_token_response(), calls), redirect_uri="http://localhost/cb")
    _, verifier = client.authorization_url()
    token = await client.exchange("code-1")

    assert token.access_token == "at-1"
    assert token.refresh_token == "rt-1"
    form = calls[0]["form"]
    assert form["grant_type"] == "authorization_code"
    assert form["code"] == "code-1"
    assert form["code_verifier"] == verifier
    assert form["redirect_uri"] == "http://localhost/cb"
    assert "client_secret" not in form  # 公开客户端不带 secret


async def test_exchange_without_verifier_raises() -> None:
    client = _client(_recording_transport(_token_response()))
    with pytest.raises(OAuthError, match="code_verifier"):
        await client.exchange("code")


async def test_exchange_includes_client_secret_when_confidential() -> None:
    calls: list[dict] = []
    client = _client(_recording_transport(_token_response(), calls), client_secret="s3cr3t")
    _, verifier = client.authorization_url()
    await client.exchange("c", verifier)
    assert calls[0]["form"]["client_secret"] == "s3cr3t"


async def test_server_error_becomes_oauth_error_with_code() -> None:
    response = {"error": "invalid_grant", "error_description": "bad code"}
    client = _client(_recording_transport(response))
    _, verifier = client.authorization_url()
    with pytest.raises(OAuthError) as info:
        await client.exchange("bad", verifier)
    assert info.value.code == "invalid_grant"
    assert "bad code" in str(info.value)


async def test_response_without_access_token_raises() -> None:
    client = _client(_recording_transport({"token_type": "Bearer"}))
    _, verifier = client.authorization_url()
    with pytest.raises(OAuthError, match="拒绝"):
        await client.exchange("c", verifier)


# ------------------------------------------------------------------ 刷新


async def test_refresh_requires_refresh_token() -> None:
    client = _client(_recording_transport(_token_response()))
    client.set_token(OAuthToken(access_token="old", expires_at=time.time() + 3600))
    with pytest.raises(OAuthError, match="没有 refresh_token"):
        await client.refresh()


async def test_refresh_keeps_old_refresh_token_when_server_omits_it() -> None:
    client = _client(_recording_transport(_token_response(access_token="at-2", refresh_token=None)))
    client.set_token(OAuthToken(access_token="at-1", refresh_token="rt-keep", expires_at=0))
    fresh = await client.refresh()
    assert fresh.access_token == "at-2"
    assert fresh.refresh_token == "rt-keep"


async def test_headers_refreshes_when_expired() -> None:
    calls: list[dict] = []
    client = _client(_recording_transport(_token_response(access_token="new"), calls))
    # expires_at 已过期（用 0 保证 is_expired 为真）
    client.set_token(
        OAuthToken(access_token="old", refresh_token="rt", expires_at=0)
    )
    headers = await client.aheaders()
    assert headers["Authorization"] == "Bearer new"
    assert calls[0]["form"]["grant_type"] == "refresh_token"


async def test_headers_does_not_refresh_when_valid() -> None:
    calls: list[dict] = []
    client = _client(_recording_transport(_token_response(), calls))
    client.set_token(OAuthToken(access_token="ok", expires_at=time.time() + 3600))
    headers = await client.aheaders()
    assert headers["Authorization"] == "Bearer ok"
    assert calls == []


async def test_headers_without_token_raises() -> None:
    with pytest.raises(OAuthError, match="尚未授权"):
        await _client().aheaders()


async def test_expired_without_refresh_token_raises() -> None:
    client = _client()
    client.set_token(OAuthToken(access_token="old", expires_at=0))
    with pytest.raises(OAuthError, match="需要重新授权"):
        await client.aheaders()


# ------------------------------------------------------------------ 与传输对接


def test_sync_headers_works_outside_event_loop() -> None:
    """``headers()`` 的同步版本是给 StreamableHttpTransport 的工作线程用的。"""
    client = _client()
    client.set_token(OAuthToken(access_token="sync-ok", expires_at=time.time() + 3600))
    assert client.headers()["Authorization"] == "Bearer sync-ok"


def test_sync_headers_rejects_call_inside_event_loop() -> None:
    """在事件循环线程里同步调用会阻塞——宁可直接报错，也不要卡死。"""
    import asyncio

    client = _client()
    client.set_token(OAuthToken(access_token="x", expires_at=0, refresh_token="rt"))

    async def scenario() -> None:
        with pytest.raises(OAuthError, match="aheaders"):
            client.headers()

    asyncio.run(scenario())


# ------------------------------------------------------------------ token 序列化


def test_token_mapping_roundtrip() -> None:
    token = OAuthToken(
        access_token="a", token_type="Bearer", expires_at=123.0, refresh_token="r", scope="s"
    )
    assert OAuthToken.from_mapping(token.to_mapping()) == token


def test_token_from_mapping_requires_access_token() -> None:
    with pytest.raises(OAuthError, match="access_token"):
        OAuthToken.from_mapping({"token_type": "Bearer"})


def test_token_without_expiry_never_expires() -> None:
    assert OAuthToken(access_token="x", expires_at=None).is_expired() is False


def test_urllib_transport_maps_oauth_error_body(monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.error

    from apexpilot.agentkit.mcp import oauth

    body = json.dumps({"error": "invalid_client"}).encode()

    def boom(*args, **kwargs):
        raise urllib.error.HTTPError(
            url="http://x", code=400, msg="bad", hdrs=None, fp=_FakeFp(body)
        )

    monkeypatch.setattr(oauth.urllib.request, "urlopen", boom)
    payload = oauth._urllib_transport("http://x", {}, b"{}", 1.0)
    assert payload["error"] == "invalid_client"


class _FakeFp:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self, *args) -> bytes:
        return self._data

    def close(self) -> None:
        pass
