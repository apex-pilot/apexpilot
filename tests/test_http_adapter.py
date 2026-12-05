"""``adapters/http`` 的验证。

用自建的 ASGI test client（直接喂 scope/receive/send），不引第三方。
重点：认证在路由之前、错误码不混成 500、500 不泄露内部细节。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest

from apexpilot.adapters.http import Request, Response, Router, create_asgi_app, map_error
from apexpilot.gateway.auth import (
    AuthGateway,
    HmacTokenVerifier,
    RateLimit,
    RateLimitedError,
)

SECRET = "asgi-test-secret-key-long-enough"


def make_token(*, sub: str = "u1", scopes: str = "") -> str:
    import base64
    import hashlib
    import hmac as hmac_mod

    def b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    header = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload_obj: dict[str, Any] = {"sub": sub}
    if scopes:
        payload_obj["scope"] = scopes
    payload = b64(json.dumps(payload_obj).encode())
    sig = hmac_mod.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest()
    return f"{header}.{payload}.{b64(sig)}"


class Client:
    """最小 ASGI 测试客户端。"""

    def __init__(self, app: Any) -> None:
        self.app = app

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        query: str = "",
    ) -> tuple[int, dict[str, str], Any]:
        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "query_string": query.encode("latin-1"),
            "headers": [
                (k.lower().encode("latin-1"), v.encode("latin-1"))
                for k, v in (headers or {}).items()
            ],
        }
        sent: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": body, "more_body": False}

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

        try:
            decoded = json.loads(payload) if payload else None
        except ValueError:
            decoded = payload
        return status, response_headers, decoded


def build(*, auth: AuthGateway | None = None, **kwargs: Any) -> tuple[Client, Router]:
    router = Router()

    def healthz(_request: Request) -> Response:
        return Response.json({"ok": True})

    def whoami(request: Request) -> Response:
        principal = request.principal
        return Response.json(
            {
                "subject": getattr(principal, "subject_id", None),
                "tenant": getattr(principal, "tenant_id", None),
            }
        )

    def echo(request: Request) -> Response:
        return Response.json({"received": request.json(), "query": dict(request.query)})

    def item(request: Request) -> Response:
        return Response.json({"id": request.params["item_id"]})

    def boom(_request: Request) -> Response:
        raise RuntimeError("数据库密码是 hunter2")

    def bad_return(_request: Request) -> Any:
        return {"not": "a Response"}

    router.get("/healthz", healthz)
    router.get("/whoami", whoami)
    router.post("/echo", echo)
    router.get("/items/{item_id}", item)
    router.get("/boom", boom)
    router.get("/bad", bad_return)

    app = create_asgi_app(router=router, auth=auth, **kwargs)
    return Client(app), router


# ---------------------------------------------------------------- 基本路由
def test_healthz_is_public() -> None:
    client, _ = build(auth=AuthGateway(HmacTokenVerifier(SECRET)))

    status, _, payload = client.request("GET", "/healthz")

    assert status == 200
    assert payload == {"ok": True}


def test_unknown_path_returns_404() -> None:
    client, _ = build()

    status, _, payload = client.request("GET", "/nope")

    assert status == 404
    assert payload["error"]["code"] == "not_found"


def test_wrong_method_returns_405_with_allow_header() -> None:
    """路径存在但方法不对应该是 405 + Allow，不是含糊的 404。"""
    client, _ = build()

    status, headers, payload = client.request("DELETE", "/whoami")

    assert status == 405
    assert "GET" in headers["allow"]
    assert payload["error"]["code"] == "method_not_allowed"


def test_path_parameters_are_extracted() -> None:
    client, _ = build()

    status, _, payload = client.request("GET", "/items/abc-123")

    assert status == 200
    assert payload["id"] == "abc-123"


def test_query_and_json_body_are_parsed() -> None:
    client, _ = build()

    status, _, payload = client.request(
        "POST",
        "/echo",
        body=json.dumps({"hello": "世界"}).encode(),
        query="page=2&size=10",
    )

    assert status == 200
    assert payload["received"] == {"hello": "世界"}
    assert payload["query"] == {"page": "2", "size": "10"}


def test_response_carries_request_id() -> None:
    client, _ = build()

    _, headers, _ = client.request("GET", "/healthz")

    assert len(headers["x-request-id"]) == 8


# ---------------------------------------------------------------- 认证
def test_missing_token_returns_401() -> None:
    client, _ = build(auth=AuthGateway(HmacTokenVerifier(SECRET)))

    status, _, payload = client.request("GET", "/whoami")

    assert status == 401
    assert payload["error"]["code"] == "missing_credential"


def test_valid_token_reaches_handler_with_principal() -> None:
    client, _ = build(auth=AuthGateway(HmacTokenVerifier(SECRET)))

    status, _, payload = client.request(
        "GET", "/whoami", headers={"Authorization": f"Bearer {make_token(sub='alice')}"}
    )

    assert status == 200
    assert payload["subject"] == "alice"


def test_expired_token_returns_401_with_specific_code() -> None:
    """过期与签名错必须是不同 code：客户端据此决定刷新还是报错。"""
    import base64
    import hashlib
    import hmac as hmac_mod

    def b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    header = b64(json.dumps({"alg": "HS256"}).encode())
    payload = b64(json.dumps({"sub": "u1", "exp": time.time() - 100}).encode())
    sig = b64(
        hmac_mod.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest()
    )
    client, _ = build(auth=AuthGateway(HmacTokenVerifier(SECRET)))

    status, _, body = client.request(
        "GET", "/whoami", headers={"Authorization": f"Bearer {header}.{payload}.{sig}"}
    )

    assert status == 401
    assert body["error"]["code"] == "expired_token"


def test_rate_limit_returns_429_with_retry_after() -> None:
    gateway = AuthGateway(
        HmacTokenVerifier(SECRET),
        rate_limit=RateLimit(capacity=1, refill_per_second=0.001),
        clock=lambda: 1000.0,
    )
    client, _ = build(auth=gateway)
    headers = {"Authorization": f"Bearer {make_token()}"}

    client.request("GET", "/whoami", headers=headers)
    status, response_headers, payload = client.request("GET", "/whoami", headers=headers)

    assert status == 429
    assert payload["error"]["code"] == "rate_limited"
    assert "retry-after" in response_headers


def test_auth_runs_before_routing() -> None:
    """未认证访问一个不存在的路径也应该先被 401 拦住。

    如果先查路由，攻击者就能用 404/401 的差异探出有哪些端点。
    """
    client, _ = build(auth=AuthGateway(HmacTokenVerifier(SECRET)))

    status, _, _ = client.request("GET", "/secret-that-does-not-exist")

    assert status == 401


# ---------------------------------------------------------------- 错误处理
def test_handler_exception_returns_500_without_leaking_details() -> None:
    """异常信息里常有内部结构、连接串。给外部只能看到请求 id。"""
    client, _ = build()

    status, _, payload = client.request("GET", "/boom")

    assert status == 500
    assert payload["error"]["code"] == "internal_error"
    assert "hunter2" not in json.dumps(payload, ensure_ascii=False)


def test_non_response_return_returns_500() -> None:
    client, _ = build()

    status, _, payload = client.request("GET", "/bad")

    assert status == 500
    assert payload["error"]["code"] == "internal_error"


def test_oversized_body_returns_413() -> None:
    client, _ = build(max_body_bytes=10)

    status, _, payload = client.request("POST", "/echo", body=b"x" * 100)

    assert status == 413
    assert payload["error"]["code"] == "payload_too_large"


def test_duplicate_route_is_rejected_at_assembly() -> None:
    router = Router()
    router.get("/a", lambda r: Response.json({}))

    with pytest.raises(ValueError, match="已注册"):
        router.get("/a", lambda r: Response.json({}))


def test_route_requires_leading_slash() -> None:
    with pytest.raises(ValueError, match="必须以 / 开头"):
        Router().get("healthz", lambda r: Response.json({}))


def test_map_error_defaults_to_500() -> None:
    response = map_error(ValueError("随便什么"))

    assert response.status == 500


def test_map_error_handles_rate_limit() -> None:
    response = map_error(RateLimitedError("k", 1.5))

    assert response.status == 429
    assert response.headers["retry-after"] == "1.50"
