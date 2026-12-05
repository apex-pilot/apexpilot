"""``examples/demo_server`` 的端到端验证。

这不是「测 demo 的代码」而是「测 SDK 三项能力能不能真的装起来跑」：
auth 签发的 token 能被 adapters/http 认出来、scope 判定生效、metering 记得上账。

如果这个文件红了，说明四项能力之间的接口对不上——那比单元测试失败严重得多。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from apexpilot.gateway.auth import RateLimit
from demo_server.app import build

SECRET = "demo-test-secret-key-long-enough"


class Client:
    """最小 ASGI 客户端（不引第三方）。"""

    def __init__(self, app: Any) -> None:
        self.app = app

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: Any = None,
    ) -> tuple[int, dict[str, str], Any]:
        raw = b"" if body is None else json.dumps(body).encode()
        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "query_string": b"",
            "headers": [
                (k.lower().encode("latin-1"), v.encode("latin-1"))
                for k, v in (headers or {}).items()
            ],
        }
        sent: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": raw, "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        asyncio.run(self.app(scope, receive, send))

        status = 0
        response_headers: dict[str, str] = {}
        payload = b""
        for message in sent:
            if message["type"] == "http.response.start":
                status = message["status"]
                response_headers = {
                    k.decode("latin-1"): v.decode("latin-1") for k, v in message["headers"]
                }
            elif message["type"] == "http.response.body":
                payload += message.get("body", b"")
        return status, response_headers, (json.loads(payload) if payload else None)


def make_client(**kwargs: Any) -> tuple[Client, Any]:
    bundle = build(secret=SECRET, **kwargs)
    return Client(bundle.app), bundle


def login(client: Client, *, sub: str = "alice", scopes: list[str] | None = None) -> str:
    status, _, payload = client.request(
        "POST",
        "/auth/dev-token",
        body={"sub": sub, "scopes": scopes if scopes is not None else ["chat"]},
    )
    assert status == 200, payload
    return payload["access_token"]


# ---------------------------------------------------------------- 公开端点
def test_healthz_needs_no_token() -> None:
    client, _ = make_client()

    status, _, payload = client.request("GET", "/healthz")

    assert status == 200
    assert payload["service"] == "apexpilot-demo"


def test_dev_token_issues_a_usable_token() -> None:
    """核心链路：签发的 token 必须能被 adapters/http 的认证层认出来。"""
    client, _ = make_client()

    token = login(client, sub="alice")
    status, _, payload = client.request(
        "GET", "/auth/whoami", headers={"authorization": f"Bearer {token}"}
    )

    assert status == 200
    assert payload["subject"] == "alice"


def test_dev_token_carries_tenant_and_scopes() -> None:
    client, _ = make_client()

    status, _, payload = client.request(
        "POST", "/auth/dev-token", body={"sub": "bob", "tenant": "acme", "scopes": ["chat", "read"]}
    )
    token = payload["access_token"]
    _, _, who = client.request(
        "GET", "/auth/whoami", headers={"authorization": f"Bearer {token}"}
    )

    assert status == 200
    assert who["tenant"] == "acme"
    assert who["scopes"] == ["chat", "read"]


# ---------------------------------------------------------------- 认证与授权
def test_protected_route_requires_token() -> None:
    client, _ = make_client()

    status, _, payload = client.request("GET", "/auth/whoami")

    assert status == 401
    assert payload["error"]["code"] == "missing_credential"


def test_bad_token_is_rejected() -> None:
    client, _ = make_client()

    status, _, payload = client.request(
        "GET", "/auth/whoami", headers={"authorization": "Bearer not.a.token"}
    )

    assert status == 401
    assert payload["error"]["code"] in {"invalid_token", "expired_token"}


def test_scope_is_enforced() -> None:
    client, _ = make_client()
    token = login(client, sub="reader", scopes=["read"])

    status, _, payload = client.request(
        "POST", "/echo", headers={"authorization": f"Bearer {token}"}, body={}
    )

    assert status == 403
    assert payload["error"]["code"] == "forbidden"


def test_scope_holder_passes() -> None:
    client, _ = make_client()
    token = login(client, sub="chatter", scopes=["chat"])

    status, _, payload = client.request(
        "POST", "/echo", headers={"authorization": f"Bearer {token}"}, body={"hi": "世界"}
    )

    assert status == 200
    assert payload["received"] == {"hi": "世界"}


# ---------------------------------------------------------------- 输入校验
def test_non_object_body_is_400_not_500() -> None:
    """「客户端传错了」与「服务端炸了」必须分开，否则排障方向全错。"""
    client, _ = make_client()

    status, _, payload = client.request("POST", "/auth/dev-token", body=["not", "an", "object"])

    assert status == 400
    assert payload["error"]["code"] == "bad_request"


# ---------------------------------------------------------------- 计量
def test_usage_records_calls() -> None:
    client, _ = make_client()
    token = login(client)
    for _ in range(3):
        client.request("GET", "/auth/whoami", headers={"authorization": f"Bearer {token}"})

    status, _, payload = client.request(
        "GET", "/usage", headers={"authorization": f"Bearer {token}"}
    )

    assert status == 200
    routes = {item["name"]: item for item in payload["by_route"]}
    assert routes["GET /auth/whoami"]["calls"] == 3
    assert payload["totals"]["calls"] >= 4
    assert payload["dropped"] == 0


# ---------------------------------------------------------------- 限流
def test_public_endpoint_is_rate_limited_too() -> None:
    """``/auth/dev-token`` 绕过认证=绕过认证里的限流，必须自己补一道。"""
    client, _ = make_client(rate_limit=RateLimit(capacity=2, refill_per_second=0.001))

    statuses = [client.request("POST", "/auth/dev-token", body={"sub": "x"})[0] for _ in range(3)]

    assert statuses[:2] == [200, 200]
    assert statuses[2] == 429


def test_rate_limit_returns_retry_after() -> None:
    client, _ = make_client(rate_limit=RateLimit(capacity=1, refill_per_second=0.5))
    token = login(client)

    client.request("GET", "/auth/whoami", headers={"authorization": f"Bearer {token}"})
    status, headers, payload = client.request(
        "GET", "/auth/whoami", headers={"authorization": f"Bearer {token}"}
    )

    assert status == 429
    assert "retry-after" in headers
    assert payload["error"]["code"] == "rate_limited"
