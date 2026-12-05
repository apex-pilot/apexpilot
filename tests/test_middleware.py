"""``adapters/http/middleware`` 的验证。

最重要的两条放在最前面——它们就是 G-MW 门禁本身：

1. 流式响应**不能被缓冲**：首字节必须显著早于末字节，且分片数不变；
2. 幂等键**只能执行一次**：串行、并发、跨身份三种情形都要对。

其余用例逐层守各自的判断点。每条断言都对应一个具体的错误形态，不做「跑通即通过」。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from typing import Any

import pytest

from apexpilot.adapters.http import (
    LAYER_ORDER,
    AuditMiddleware,
    CORSMiddleware,
    IdempotencyMiddleware,
    IdentityMiddleware,
    Layer,
    MiddlewareChain,
    QuotaMeterMiddleware,
    RateLimitMiddleware,
    Response,
    TenantContextMiddleware,
    TraceContextMiddleware,
    UnifiedResponseMiddleware,
    execution_order,
)
from apexpilot.adapters.http.middleware import PRINCIPAL_KEY, TENANT_KEY, _IdempotentEntry
from apexpilot.gateway.auth import (
    AuthGateway,
    HmacTokenVerifier,
    RateLimit,
    RateLimiter,
    sign_token,
)
from apexpilot.kernel.metering import Meter, Quota

SECRET = "middleware-test-secret-key-long-enough"
JSON_HEADERS = {"content-type": "application/json; charset=utf-8"}
SSE_HEADERS = {"content-type": "text/event-stream; charset=utf-8"}


# ------------------------------------------------------------------ 测试脚手架
class Recorder:
    """收集 ASGI 出站消息与到达时刻。"""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.times: list[float] = []

    async def __call__(self, message: dict[str, Any]) -> None:
        self.messages.append(message)
        self.times.append(time.monotonic())

    @property
    def status(self) -> int:
        return int(self.messages[0].get("status", 0))

    @property
    def headers(self) -> dict[str, str]:
        merged: dict[str, str] = {}
        for key, value in self.messages[0].get("headers", []):
            merged[key.decode("latin-1").lower()] = value.decode("latin-1")
        return merged

    @property
    def body(self) -> bytes:
        return b"".join(
            m.get("body", b"") for m in self.messages if m.get("type") == "http.response.body"
        )

    @property
    def chunks(self) -> list[bytes]:
        return [
            m.get("body", b"")
            for m in self.messages
            if m.get("type") == "http.response.body" and m.get("body")
        ]

    def json(self) -> Any:
        return json.loads(self.body)


def _scope(
    path: str = "/x",
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": b"",
        "headers": [
            (key.lower().encode("latin-1"), value.encode("latin-1"))
            for key, value in (headers or {}).items()
        ],
    }


def _receive(body: bytes = b""):
    pending = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive() -> dict[str, Any]:
        if pending:
            return pending.pop(0)
        return {"type": "http.request", "body": b"", "more_body": False}

    return receive


async def _call(
    app: Any,
    *,
    path: str = "/x",
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> Recorder:
    recorder = Recorder()
    await app(_scope(path, method=method, headers=headers), _receive(body), recorder)
    return recorder


def _json_app(payload: Any = None, *, status: int = 200, counter: list[int] | None = None):
    """一个最小的业务 app：可选地记一次调用、回一段 JSON。"""
    data = {"ok": True} if payload is None else payload

    async def app(scope, receive, send):
        if counter is not None:
            counter.append(1)
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(k.encode(), v.encode()) for k, v in JSON_HEADERS.items()],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": json.dumps(data).encode(),
                "more_body": False,
            }
        )

    return app


def _gateway(*, rate_limit: RateLimit | None = None) -> AuthGateway:
    return AuthGateway(HmacTokenVerifier(SECRET), rate_limit=rate_limit)


def _token(subject: str = "u1", tenant: str | None = "t1", *scopes: str) -> str:
    return sign_token(SECRET, subject=subject, tenant=tenant, scopes=scopes or ("read",))


# ================================================================== G-MW 门禁
async def test_gmw_streaming_is_not_buffered() -> None:
    """G-MW①：SSE 必须逐片到达，首字节显著早于末字节。

    如果实现退回 ``BaseHTTPMiddleware`` 语义（攒齐再发），下面这个断言会立刻挂：
    三片会几乎同时到达，时间差趋近 0。
    """

    async def app(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(k.encode(), v.encode()) for k, v in SSE_HEADERS.items()],
            }
        )
        for index in range(3):
            await send(
                {
                    "type": "http.response.body",
                    "body": f"data: {index}\n\n".encode(),
                    "more_body": True,
                }
            )
            await asyncio.sleep(0.03)
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    chain = MiddlewareChain(app, [TraceContextMiddleware(), UnifiedResponseMiddleware()])
    recorder = await _call(chain, path="/stream")

    assert recorder.chunks == [b"data: 0\n\n", b"data: 1\n\n", b"data: 2\n\n"]
    body_indexes = [
        i
        for i, message in enumerate(recorder.messages)
        if message.get("type") == "http.response.body" and message.get("body")
    ]
    first, last = body_indexes[0], body_indexes[-1]
    assert recorder.times[last] - recorder.times[first] > 0.05, "流式被缓冲了"


async def test_gmw_streaming_keeps_original_body_untouched() -> None:
    """G-MW①续：SSE 的分片内容一个字节都不能被改写。"""

    async def app(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        payload = b'{"code":0,"already":"mine"}\n\n'
        await send({"type": "http.response.body", "body": payload, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    chain = MiddlewareChain(app, [UnifiedResponseMiddleware()])
    recorder = await _call(chain, path="/sse")
    assert recorder.body == b'{"code":0,"already":"mine"}\n\n'


async def test_gmw_idempotent_executes_once() -> None:
    """G-MW②：同键两次调用，业务只执行一次，第二次拿回同样的结果。"""
    counter: list[int] = []
    chain = MiddlewareChain(_json_app(counter=counter), [IdempotencyMiddleware()])
    headers = {"idempotency-key": "k1", "authorization": "Bearer token-a"}

    first = await _call(chain, method="POST", headers=headers)
    second = await _call(chain, method="POST", headers=headers)

    assert len(counter) == 1
    assert first.body == second.body
    assert "x-idempotent-replay" not in first.headers
    assert second.headers.get("x-idempotent-replay") == "true"


async def test_gmw_idempotent_concurrent_same_key_runs_once() -> None:
    """G-MW②续：同键并发——第二个请求必须等第一个的结果，而不是再执行一遍。"""
    counter: list[int] = []

    async def app(scope, receive, send):
        counter.append(1)
        serial = len(counter)
        await asyncio.sleep(0.05)
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": json.dumps({"serial": serial}).encode(),
                "more_body": False,
            }
        )

    chain = MiddlewareChain(app, [IdempotencyMiddleware()])
    headers = {"idempotency-key": "race", "authorization": "Bearer t"}
    first, second = await asyncio.gather(
        _call(chain, method="POST", headers=headers),
        _call(chain, method="POST", headers=headers),
    )

    assert len(counter) == 1
    assert first.json() == second.json() == {"serial": 1}
    marked = [r for r in (first, second) if r.headers.get("x-idempotent-replay") == "true"]
    assert len(marked) == 1


async def test_gmw_all_three_layers_present_together() -> None:
    """G-MW：三者同时在（Trace + Idempotency + Unified），且互不破坏。"""
    counter: list[int] = []
    chain = MiddlewareChain(
        _json_app(counter=counter),
        [TraceContextMiddleware(), IdempotencyMiddleware(), UnifiedResponseMiddleware()],
    )
    headers = {"idempotency-key": "both", "authorization": "Bearer t", "x-trace-id": "a" * 32}

    first = await _call(chain, method="POST", headers=headers)
    second = await _call(chain, method="POST", headers=headers)

    assert len(counter) == 1
    assert first.headers["x-trace-id"] == "a" * 32
    payload = first.json()
    assert payload["code"] == 0
    assert payload["trace_id"] == "a" * 32
    assert second.headers.get("x-idempotent-replay") == "true"


# ================================================================== 层序
def test_layer_order_matches_architecture() -> None:
    """层序逐字对应架构 §7：改顺序等于改契约。"""
    assert LAYER_ORDER == (
        Layer.TRACE_CONTEXT,
        Layer.SUBDOMAIN_PREVIEW,
        Layer.CORS,
        Layer.IDEMPOTENCY,
        Layer.IDENTITY,
        Layer.TENANT_CONTEXT,
        Layer.QUOTA_METER,
        Layer.RATE_LIMIT,
        Layer.AUDIT,
        Layer.UNIFIED_RESPONSE,
    )


def test_unified_response_runs_outermost() -> None:
    """语义最内 = 实现最外。两者关系只在这里表达一次。"""
    order = execution_order(LAYER_ORDER)
    assert order[0] is Layer.UNIFIED_RESPONSE
    assert LAYER_ORDER[-1] is Layer.UNIFIED_RESPONSE
    assert order[1:] == LAYER_ORDER[:-1]


def test_execution_order_skips_absent_layers() -> None:
    order = execution_order([Layer.TRACE_CONTEXT, Layer.AUDIT, Layer.UNIFIED_RESPONSE])
    assert order == (Layer.UNIFIED_RESPONSE, Layer.TRACE_CONTEXT, Layer.AUDIT)


def test_chain_reports_logical_order_not_input_order() -> None:
    chain = MiddlewareChain(
        _json_app(), [UnifiedResponseMiddleware(), AuditMiddleware(), TraceContextMiddleware()]
    )
    assert chain.layers() == (Layer.TRACE_CONTEXT, Layer.AUDIT, Layer.UNIFIED_RESPONSE)
    assert chain.order() == (Layer.UNIFIED_RESPONSE, Layer.TRACE_CONTEXT, Layer.AUDIT)


def test_chain_rejects_duplicate_layer() -> None:
    with pytest.raises(ValueError, match="两次"):
        MiddlewareChain(_json_app(), [TraceContextMiddleware(), TraceContextMiddleware()])


def test_chain_rejects_non_middleware() -> None:
    with pytest.raises(TypeError):
        MiddlewareChain(_json_app(), [lambda scope, receive, send: None])  # type: ignore[list-item]


def test_chain_rejects_shared_limiter_between_identity_and_ratelimit() -> None:
    """共用一个 RateLimiter = 一个请求扣两次令牌，额度腰斩且没人看得出来。"""
    limiter = RateLimiter(RateLimit(capacity=10))
    auth = AuthGateway(HmacTokenVerifier(SECRET), rate_limit=RateLimit(capacity=10))
    # 让 auth 内部与 RateLimit 层共用同一个实例（复现错误装配）
    object.__setattr__(auth, "_limiter", limiter)
    with pytest.raises(ValueError, match="同一个 RateLimiter"):
        MiddlewareChain(_json_app(), [IdentityMiddleware(auth), RateLimitMiddleware(limiter)])


async def test_chain_passes_non_http_scope_straight_through() -> None:
    seen: list[str] = []

    async def app(scope, receive, send):
        seen.append(scope["type"])

    chain = MiddlewareChain(app, [UnifiedResponseMiddleware(), AuditMiddleware()])
    await chain({"type": "lifespan"}, _receive(), Recorder())
    assert seen == ["lifespan"]


# ================================================================== TraceContext
async def test_trace_id_generated_when_absent() -> None:
    chain = MiddlewareChain(_json_app(), [TraceContextMiddleware()])
    recorder = await _call(chain)
    trace_id = recorder.headers["x-trace-id"]
    assert len(trace_id) == 32
    assert all(ch in "0123456789abcdef" for ch in trace_id)


async def test_trace_id_is_propagated_and_echoed() -> None:
    chain = MiddlewareChain(_json_app(), [TraceContextMiddleware(), UnifiedResponseMiddleware()])
    recorder = await _call(chain, headers={"x-trace-id": "0123456789abcdef0123456789abcdef"})
    assert recorder.headers["x-trace-id"] == "0123456789abcdef0123456789abcdef"
    assert recorder.json()["trace_id"] == "0123456789abcdef0123456789abcdef"


async def test_trace_id_falls_back_to_request_id() -> None:
    chain = MiddlewareChain(_json_app(), [TraceContextMiddleware()])
    recorder = await _call(chain, headers={"x-request-id": "abcdef0123456789"})
    assert recorder.headers["x-trace-id"] == "abcdef0123456789"


@pytest.mark.parametrize(
    "hostile",
    [
        "abcd\r\nX-Injected: 1",
        "short",
        "z" * 32,
        "a" * 100,
    ],
)
async def test_trace_id_rejects_hostile_input(hostile: str) -> None:
    """客户端可控的 trace id 直接回显 = 响应头注入。过滤后必须重新生成。"""
    chain = MiddlewareChain(_json_app(), [TraceContextMiddleware()])
    recorder = await _call(chain, headers={"x-trace-id": hostile})
    echo = recorder.headers["x-trace-id"]
    assert echo != hostile
    assert len(echo) == 32
    assert "\r" not in echo and "\n" not in echo


# ================================================================== CORS
async def test_cors_adds_headers_for_allowed_origin() -> None:
    chain = MiddlewareChain(_json_app(), [CORSMiddleware(["http://ok.test"])])
    recorder = await _call(chain, headers={"origin": "http://ok.test"})
    assert recorder.headers["access-control-allow-origin"] == "http://ok.test"
    assert recorder.headers["access-control-allow-credentials"] == "true"


async def test_cors_ignores_unknown_origin() -> None:
    chain = MiddlewareChain(_json_app(), [CORSMiddleware(["http://ok.test"])])
    recorder = await _call(chain, headers={"origin": "http://evil.test"})
    assert "access-control-allow-origin" not in recorder.headers


async def test_cors_preflight_short_circuits() -> None:
    counter: list[int] = []
    chain = MiddlewareChain(_json_app(counter=counter), [CORSMiddleware(["http://ok.test"])])
    recorder = await _call(
        chain,
        method="OPTIONS",
        headers={
            "origin": "http://ok.test",
            "access-control-request-method": "POST",
            "access-control-request-headers": "authorization",
        },
    )
    assert recorder.status == 204
    assert recorder.headers["access-control-allow-methods"]
    assert counter == [], "预检不该进业务"


async def test_cors_merges_existing_vary() -> None:
    async def app(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"vary", b"accept-encoding"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": b"{}", "more_body": False})

    chain = MiddlewareChain(app, [CORSMiddleware(["http://ok.test"])])
    recorder = await _call(chain, headers={"origin": "http://ok.test"})
    assert recorder.headers["vary"] == "accept-encoding, origin"


# ================================================================== Identity
async def test_identity_rejects_missing_token() -> None:
    chain = MiddlewareChain(
        _json_app(), [IdentityMiddleware(_gateway()), UnifiedResponseMiddleware()]
    )
    recorder = await _call(chain)
    assert recorder.status == 401
    payload = recorder.json()
    # 认证失败的响应也必须被统一包装——这正是「Unified 最外」要证明的事
    assert payload["code"] == "missing_credential"
    assert payload["data"] is None


async def test_identity_puts_principal_and_tenant_into_scope() -> None:
    seen: dict[str, Any] = {}

    async def app(scope, receive, send):
        seen["principal"] = scope["state"].get(PRINCIPAL_KEY)
        seen["tenant"] = scope["state"].get(TENANT_KEY)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}", "more_body": False})

    token = _token("u7", "t9")
    chain = MiddlewareChain(app, [IdentityMiddleware(_gateway())])
    await _call(chain, headers={"authorization": f"Bearer {token}"})
    assert seen["principal"].subject_id == "u7"
    assert seen["tenant"] == "t9"


async def test_identity_skips_public_path() -> None:
    seen: dict[str, Any] = {}

    async def app(scope, receive, send):
        seen["principal"] = scope["state"].get(PRINCIPAL_KEY)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}", "more_body": False})

    chain = MiddlewareChain(app, [IdentityMiddleware(_gateway(), public_paths={"/healthz"})])
    recorder = await _call(chain, path="/healthz")
    assert recorder.status == 200
    assert seen["principal"] is None


async def test_identity_optional_returns_anonymous() -> None:
    seen: dict[str, Any] = {}

    async def app(scope, receive, send):
        seen["principal"] = scope["state"].get(PRINCIPAL_KEY)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}", "more_body": False})

    chain = MiddlewareChain(app, [IdentityMiddleware(_gateway(), optional=True)])
    recorder = await _call(chain)
    assert recorder.status == 200
    assert seen["principal"].is_anonymous is True


async def test_identity_stops_double_authentication_with_app() -> None:
    """链里有 Identity 时，ApexHttpApp 不该再验一次签（否则限流额度翻倍）。"""
    from apexpilot.adapters.http import Router, create_asgi_app

    gateway = _gateway(rate_limit=RateLimit(capacity=2, refill_per_second=0.001))
    router = Router()
    router.add(
        "GET",
        "/probe",
        lambda request: Response.json({"sub": request.principal.subject_id}),
    )
    app = create_asgi_app(router=router, auth=gateway)
    chain = MiddlewareChain(app, [IdentityMiddleware(gateway)])
    token = _token("u1")

    for _ in range(2):  # capacity=2，若双重扣减，第二次就会 429
        recorder = await _call(chain, path="/probe", headers={"authorization": f"Bearer {token}"})
        assert recorder.status == 200


# ================================================================== RateLimit
async def test_rate_limit_counts_by_subject_not_token() -> None:
    """换 token 不该重置额度——这是 §6.3 的历史缺陷，必须有测试守。"""
    auth = _gateway()
    limiter = RateLimiter(RateLimit(capacity=1, refill_per_second=0.001))
    chain = MiddlewareChain(
        _json_app(), [IdentityMiddleware(auth), RateLimitMiddleware(limiter, auth=auth)]
    )
    first_token = _token("u1", "t1", "read")
    second_token = _token("u1", "t1", "write")
    assert first_token != second_token

    first = await _call(chain, headers={"authorization": f"Bearer {first_token}"})
    second = await _call(chain, headers={"authorization": f"Bearer {second_token}"})
    assert first.status == 200
    assert second.status == 429


async def test_rate_limit_rejects_with_retry_metadata() -> None:
    limiter = RateLimiter(RateLimit(capacity=1, refill_per_second=0.001))
    chain = MiddlewareChain(_json_app(), [RateLimitMiddleware(limiter)])
    first = await _call(chain)
    second = await _call(chain)
    assert first.status == 200
    assert second.status == 429
    assert second.headers["x-ratelimit-remaining"] == "0"


# ================================================================== QuotaMeter
async def test_quota_meter_blocks_after_quota_exhausted() -> None:
    meter = Meter(max_events=10)
    chain = MiddlewareChain(
        _json_app(), [QuotaMeterMiddleware(meter, Quota(max_calls=2))]
    )
    statuses = [(await _call(chain)).status for _ in range(3)]
    assert statuses == [200, 200, 429]


async def test_quota_meter_records_one_call_per_request() -> None:
    meter = Meter(max_events=10)
    chain = MiddlewareChain(
        _json_app(), [QuotaMeterMiddleware(meter, Quota(max_calls=10))]
    )
    await _call(chain)
    await _call(chain)
    assert len(meter.history()) == 2
    assert all(event.calls == 1 for event in meter.history())


async def test_quota_meter_can_skip_recording() -> None:
    meter = Meter(max_events=10)
    chain = MiddlewareChain(
        _json_app(), [QuotaMeterMiddleware(meter, Quota(max_calls=10), record=False)]
    )
    await _call(chain)
    assert meter.history() == ()


# ================================================================== TenantContext
async def test_tenant_required_rejects_without_identity() -> None:
    chain = MiddlewareChain(_json_app(), [TenantContextMiddleware(required=True)])
    recorder = await _call(chain)
    assert recorder.status == 403
    assert recorder.json()["error"]["code"] == "tenant_required"


async def test_tenant_default_fills_missing_value() -> None:
    seen: dict[str, Any] = {}

    async def app(scope, receive, send):
        seen["tenant"] = scope["state"].get(TENANT_KEY)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}", "more_body": False})

    chain = MiddlewareChain(app, [TenantContextMiddleware(default_tenant="fallback")])
    await _call(chain)
    assert seen["tenant"] == "fallback"


# ================================================================== Audit
async def test_audit_logs_one_line_without_body(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="apexpilot.audit")
    chain = MiddlewareChain(_json_app(), [AuditMiddleware()])
    await _call(chain, path="/audited", method="POST")
    records = [r for r in caplog.records if r.name == "apexpilot.audit"]
    assert len(records) == 1
    assert "POST /audited" in records[0].getMessage()
    assert "200" in records[0].getMessage()


async def test_audit_marks_slow_requests_as_warning(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="apexpilot.audit")

    async def app(scope, receive, send):
        await asyncio.sleep(0.03)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}", "more_body": False})

    chain = MiddlewareChain(app, [AuditMiddleware(slow_request_ms=1.0)])
    await _call(chain)
    assert any(r.levelno == logging.WARNING for r in caplog.records if r.name == "apexpilot.audit")


# ================================================================== UnifiedResponse
async def test_unified_wraps_success() -> None:
    chain = MiddlewareChain(_json_app({"a": 1}), [UnifiedResponseMiddleware()])
    recorder = await _call(chain)
    assert recorder.json() == {
        "code": 0,
        "message": "ok",
        "data": {"a": 1},
        "trace_id": "",
    }


async def test_unified_wraps_error_body() -> None:
    async def app(scope, receive, send):
        response = Response.error(404, "not_found", "没有这个接口")
        await send(
            {
                "type": "http.response.start",
                "status": response.status,
                "headers": [(k.encode(), v.encode()) for k, v in response.headers.items()],
            }
        )
        await send({"type": "http.response.body", "body": response.body, "more_body": False})

    chain = MiddlewareChain(app, [UnifiedResponseMiddleware()])
    recorder = await _call(chain)
    assert recorder.status == 404
    payload = recorder.json()
    assert payload["code"] == "not_found"
    assert payload["message"] == "没有这个接口"
    assert payload["data"] is None


async def test_unified_keeps_already_unified_body() -> None:
    """已经是统一体的响应只补 trace_id，不套第二层。"""
    chain = MiddlewareChain(
        _json_app({"code": 7, "message": "custom", "data": None}),
        [TraceContextMiddleware(), UnifiedResponseMiddleware()],
    )
    payload = (await _call(chain)).json()
    assert payload["code"] == 7
    assert payload["message"] == "custom"
    assert len(payload["trace_id"]) == 32


@pytest.mark.parametrize(
    "content_type,body",
    [
        ("text/plain; charset=utf-8", b"hello"),
        ("application/octet-stream", b"\x00\x01"),
        ("application/json", b"{not json"),
    ],
)
async def test_unified_passes_through_non_json(content_type: str, body: bytes) -> None:
    async def app(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", content_type.encode())],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})

    chain = MiddlewareChain(app, [UnifiedResponseMiddleware()])
    recorder = await _call(chain)
    assert recorder.body == body


async def test_unified_leaves_204_alone() -> None:
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    chain = MiddlewareChain(app, [UnifiedResponseMiddleware()])
    recorder = await _call(chain)
    assert recorder.status == 204
    assert recorder.body == b""


async def test_unified_respects_path_scope() -> None:
    """统一响应是对外契约：只包被显式点名的路径。"""
    chain = MiddlewareChain(
        _json_app({"a": 1}), [UnifiedResponseMiddleware(paths={"/wrapped"})]
    )
    wrapped = await _call(chain, path="/wrapped")
    untouched = await _call(chain, path="/legacy")
    assert wrapped.json()["code"] == 0
    assert untouched.json() == {"a": 1}


async def test_unified_skips_skip_paths() -> None:
    chain = MiddlewareChain(
        _json_app({"status": "ok"}), [UnifiedResponseMiddleware(skip_paths={"/healthz"})]
    )
    assert (await _call(chain, path="/healthz")).json() == {"status": "ok"}
    assert (await _call(chain, path="/other")).json()["code"] == 0


async def test_unified_passes_through_multi_chunk_json() -> None:
    """多分片（非 SSE）也不改写：一旦发现是分块的，就原样转发。"""

    async def app(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b'{"a":', "more_body": True})
        await send({"type": "http.response.body", "body": b"1}", "more_body": False})

    chain = MiddlewareChain(app, [UnifiedResponseMiddleware()])
    recorder = await _call(chain)
    assert recorder.body == b'{"a":1}'
    assert recorder.json() == {"a": 1}


async def test_unified_degrades_when_buffer_limit_hit() -> None:
    async def app(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        payload = b'{"big":"' + b"x" * 100 + b'"}'
        await send({"type": "http.response.body", "body": payload, "more_body": False})

    chain = MiddlewareChain(app, [UnifiedResponseMiddleware(max_buffer_bytes=10)])
    recorder = await _call(chain)
    assert recorder.json() == {"big": "x" * 100}


# ================================================================== Idempotency 细节
async def test_idempotency_without_key_is_not_cached() -> None:
    counter: list[int] = []
    chain = MiddlewareChain(_json_app(counter=counter), [IdempotencyMiddleware()])
    await _call(chain, method="POST")
    await _call(chain, method="POST")
    assert len(counter) == 2


async def test_idempotency_ignores_non_mutating_methods() -> None:
    counter: list[int] = []
    chain = MiddlewareChain(_json_app(counter=counter), [IdempotencyMiddleware()])
    headers = {"idempotency-key": "k"}
    await _call(chain, method="GET", headers=headers)
    await _call(chain, method="GET", headers=headers)
    assert len(counter) == 2


async def test_idempotency_does_not_cache_server_errors() -> None:
    """5xx 是可重试失败：缓存它等于把一次瞬时故障固化成永久结论。"""
    counter: list[int] = []
    chain = MiddlewareChain(
        _json_app({"boom": True}, status=500, counter=counter), [IdempotencyMiddleware()]
    )
    headers = {"idempotency-key": "k"}
    await _call(chain, method="POST", headers=headers)
    await _call(chain, method="POST", headers=headers)
    assert len(counter) == 2


async def test_idempotency_does_not_replay_across_identities() -> None:
    """同键不同身份不能拿到对方的结果（层序决定键里没有 subject，就靠指纹守）。"""
    counter: list[int] = []
    chain = MiddlewareChain(_json_app(counter=counter), [IdempotencyMiddleware()])
    await _call(chain, method="POST", headers={"idempotency-key": "k", "authorization": "Bearer a"})
    await _call(chain, method="POST", headers={"idempotency-key": "k", "authorization": "Bearer b"})
    assert len(counter) == 2


async def test_idempotency_expires_after_ttl() -> None:
    now = {"value": 1000.0}
    counter: list[int] = []
    chain = MiddlewareChain(
        _json_app(counter=counter),
        [IdempotencyMiddleware(ttl=10.0, clock=lambda: now["value"])],
    )
    headers = {"idempotency-key": "k"}
    await _call(chain, method="POST", headers=headers)
    now["value"] += 11
    await _call(chain, method="POST", headers=headers)
    assert len(counter) == 2


async def test_idempotency_prunes_to_max_entries() -> None:
    middleware = IdempotencyMiddleware(max_entries=1)
    chain = MiddlewareChain(_json_app(), [middleware])
    await _call(chain, method="POST", headers={"idempotency-key": "a"})
    await _call(chain, method="POST", headers={"idempotency-key": "b"})
    assert middleware.size == 1


async def test_idempotency_does_not_cache_streaming_response() -> None:
    counter: list[int] = []

    async def app(scope, receive, send):
        counter.append(1)
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send({"type": "http.response.body", "body": b"data: 1\n\n", "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    chain = MiddlewareChain(app, [IdempotencyMiddleware()])
    headers = {"idempotency-key": "s"}
    await _call(chain, method="POST", headers=headers)
    await _call(chain, method="POST", headers=headers)
    assert len(counter) == 2


async def test_idempotency_returns_conflict_when_first_still_running() -> None:
    """等不到就回 409，而不是再执行一遍（再执行一遍是最坏结果）。"""
    counter: list[int] = []

    async def app(scope, receive, send):
        counter.append(1)
        await asyncio.sleep(0.2)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}", "more_body": False})

    chain = MiddlewareChain(app, [IdempotencyMiddleware(wait_timeout=0.01)])
    headers = {"idempotency-key": "slow"}
    first, second = await asyncio.gather(
        _call(chain, method="POST", headers=headers),
        _call(chain, method="POST", headers=headers),
    )
    assert len(counter) == 1
    statuses = sorted([first.status, second.status])
    assert statuses == [200, 409]


# ================================================================== 工厂
async def test_build_default_chain_wires_requested_layers() -> None:
    from apexpilot.adapters.http import build_default_chain

    chain = build_default_chain(
        _json_app({"a": 1}),
        auth=_gateway(),
        cors_origins=("http://ok.test",),
        unified_paths=None,
        unified_skip=(),
    )
    assert chain.layers() == (
        Layer.TRACE_CONTEXT,
        Layer.CORS,
        Layer.IDEMPOTENCY,
        Layer.IDENTITY,
        Layer.TENANT_CONTEXT,
        Layer.AUDIT,
        Layer.UNIFIED_RESPONSE,
    )
    token = _token("u1")
    recorder = await _call(chain, headers={"authorization": f"Bearer {token}"})
    assert recorder.json()["code"] == 0


async def test_build_default_chain_can_omit_optional_layers() -> None:
    from apexpilot.adapters.http import build_default_chain

    chain = build_default_chain(
        _json_app(), idempotency=False, unified=False, audit=False
    )
    assert chain.layers() == (Layer.TRACE_CONTEXT, Layer.TENANT_CONTEXT)


def test_idempotency_survives_cross_loop_wait() -> None:
    """宿主每请求一个事件循环时（demo 的 asgi_server 就是这样），等首个结果不能炸。

    早期实现用 ``asyncio.Event``：一个 loop 造出来的 Event 在另一个 loop 上 ``await``
    会抛 "bound to a different event loop"。这条测试就是那个 bug 的回归守卫——它必须
    降级成 409，而不是 500。
    """
    middleware = IdempotencyMiddleware(wait_timeout=0.05)
    chain = MiddlewareChain(_json_app(), [middleware])
    headers = {"idempotency-key": "x", "authorization": "Bearer t"}
    fingerprint = hashlib.sha256(b"Bearer t").hexdigest()[:16]

    async def loop_a() -> None:
        middleware._entries[("POST", "/x", "x")] = _IdempotentEntry(
            fingerprint=fingerprint, expires_at=time.monotonic() + 100
        )

    asyncio.run(loop_a())
    recorder = asyncio.run(_call(chain, method="POST", headers=headers))
    assert recorder.status == 409
    assert recorder.json()["error"]["code"] == "idempotency_in_flight"
