"""``examples/demo_server`` 的端到端验证。

这不是「测 demo 的代码」而是「测 SDK 三项能力能不能真的装起来跑」：
auth 签发的 token 能被 adapters/http 认出来、scope 判定生效、metering 记得上账。

如果这个文件红了，说明四项能力之间的接口对不上——那比单元测试失败严重得多。
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from http.server import ThreadingHTTPServer
from typing import Any

from apexpilot.gateway.auth import RateLimit, sign_token
from demo_server.app import build
from demo_server.asgi_server import _Handler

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
        # 真实 ASGI 里 query 不在 path 里：带 ? 的写法要拆到 query_string，
        # 否则路由匹配拿到的是「带问号的 path」，永远 404
        if "?" in path:
            path, _, raw_query = path.partition("?")
            query_string = raw_query.encode()
        else:
            query_string = b""
        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "query_string": query_string,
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
    _, _, who = client.request("GET", "/auth/whoami", headers={"authorization": f"Bearer {token}"})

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


# ---------------------------------------------------------------- 会话池
def test_session_stats_starts_empty() -> None:
    """池刚建好时没有任何会话：``created=0`` 说明统计不是编出来的。"""
    client, _ = make_client()
    token = login(client)

    status, _, payload = client.request(
        "GET", "/session/stats", headers={"authorization": f"Bearer {token}"}
    )

    assert status == 200
    assert payload == {
        "idle": 0,
        "in_use": 0,
        "max_size": 2,
        "closed": False,
        "created": 0,
        "borrowed": 0,
    }


def test_session_borrow_reuses_the_same_session() -> None:
    """连借两次：``created`` 不涨、``session_id`` 相同 —— 复用是真的，不是每次新建。"""
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}

    first = client.request("POST", "/session/borrow", headers=headers, body={})[2]
    second = client.request("POST", "/session/borrow", headers=headers, body={})[2]

    assert first["session_id"] == second["session_id"]
    assert first["reused"] is False
    assert second["reused"] is True
    assert second["created"] == 1
    assert second["hits"] == 2

    stats = client.request("GET", "/session/stats", headers=headers)[2]
    assert stats["created"] == 1
    assert stats["borrowed"] == 2
    assert stats["idle"] == 1
    assert stats["in_use"] == 0


def test_session_burst_hits_the_cap() -> None:
    """并发 4 个、每个持有 300ms：上限 2 + 等 0.2s，必然是 2 成功 2 超时。

    这条测的是「上限真的挡住了」。如果 ``asyncio.to_thread`` 被写成直接串行，
    4 个都会成功——那面板就会把「上限生效」演示成「上限没生效」。
    """
    client, _ = make_client()
    token = login(client)

    status, _, payload = client.request(
        "POST",
        "/session/burst",
        headers={"authorization": f"Bearer {token}"},
        body={"n": 4, "hold_ms": 300},
    )

    assert status == 200
    assert payload["n"] == 4
    assert payload["ok"] == 2
    assert payload["timeout"] == 2
    assert payload["max_size"] == 2
    failures = [item for item in payload["results"] if not item["ok"]]
    assert all("超时" in item["error"] for item in failures)


def test_session_borrow_validates_input() -> None:
    """``hold_ms`` 传成字符串是 400（客户端传错），不是 500（服务端炸了）。"""
    client, _ = make_client()
    token = login(client)

    status, _, payload = client.request(
        "POST",
        "/session/borrow",
        headers={"authorization": f"Bearer {token}"},
        body={"hold_ms": "abc"},
    )

    assert status == 400
    assert payload["error"]["code"] == "bad_request"


# ---------------------------------------------------------------- 上下文压缩
def test_agent_compress_summarizes_early_turns() -> None:
    """真跑一次压缩：8 轮（16 条）在 threshold=6 下被压成「1 条摘要 + 保留段」。"""
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request(
        "POST",
        "/agent/compress",
        headers=headers,
        body={"turns": 8, "threshold": 6, "keep_recent": 2},
    )

    assert status == 200
    assert payload["before"] == 16
    assert payload["after"] < payload["before"]
    assert payload["summarized"] > 0
    assert payload["used_model"] is True
    assert payload["model_calls"] == 1
    assert payload["summary"].startswith("【早期对话摘要】")
    assert "方案 A" in payload["summary"]


def test_agent_compress_cache_avoids_second_model_call() -> None:
    """同样的历史再来一次：命中缓存，不再调模型 —— 长对话里这就是省钱的那一步。"""
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}
    body = {"turns": 8, "threshold": 6, "keep_recent": 2}

    client.request("POST", "/agent/compress", headers=headers, body=body)
    status, _, payload = client.request("POST", "/agent/compress", headers=headers, body=body)

    assert status == 200
    assert payload["cached"] is True
    assert payload["used_model"] is False
    assert payload["model_calls"] == 0


def test_agent_compress_failure_degrades_to_truncation() -> None:
    """供应商挂了也只能降级：对话不能因为摘要失败而中断。"""
    client, _ = make_client()
    token = login(client)

    status, _, payload = client.request(
        "POST",
        "/agent/compress",
        headers={"authorization": f"Bearer {token}"},
        body={"turns": 8, "threshold": 6, "keep_recent": 2, "fail": True},
    )

    assert status == 200
    assert payload["summarized"] == 0
    assert payload["used_model"] is False
    assert payload["summary"] is None
    assert "降级" in payload["note"]
    assert payload["after"] < payload["before"]


def test_agent_compress_rejects_keep_recent_not_below_threshold() -> None:
    """``keep_recent >= threshold`` 意味着永不触发压缩，必须在入口拒掉而不是静默不压。"""
    client, _ = make_client()
    token = login(client)

    status, _, payload = client.request(
        "POST",
        "/agent/compress",
        headers={"authorization": f"Bearer {token}"},
        body={"turns": 4, "threshold": 2, "keep_recent": 2},
    )

    assert status == 400
    assert payload["error"]["code"] == "bad_request"


def test_agent_compress_fail_bypasses_cache() -> None:
    """勾了 ``fail`` 就必须真的走到降级路径，不能因为上次成功而被缓存挡掉。

    这是个真实的演示陷阱：缓存键只看「被压掉那段的内容」，与供应商是否失败无关。
    先点一次成功、再勾 fail，如果不绕过缓存，面板上永远看不到「降级到截断」——
    而那个开关存在的唯一理由就是看它。
    """
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}
    body = {"turns": 8, "threshold": 6, "keep_recent": 2}

    warm = client.request("POST", "/agent/compress", headers=headers, body=body)[2]
    assert warm["used_model"] is True

    status, _, payload = client.request(
        "POST", "/agent/compress", headers=headers, body={**body, "fail": True}
    )

    assert status == 200
    assert payload["cached"] is False
    assert payload["used_model"] is False
    assert payload["summarized"] == 0
    assert "降级" in payload["note"]


# ---------------------------------------------------------------- 连接器
def test_connector_inbound_dedupes_on_second_delivery() -> None:
    """同一条消息投两遍：第二遍 duplicate=true，且 HTTP 仍是 200。

    200 不是随手写的：回 4xx/5xx 会让发送方认为失败而继续重试，形成重试风暴。
    """
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}
    body = {"channel": "echo", "external_id": "m-1", "sender": "alice", "text": "在吗"}

    first = client.request("POST", "/connector/inbound", headers=headers, body=body)[2]
    status, _, second = client.request("POST", "/connector/inbound", headers=headers, body=body)

    assert status == 200
    assert first["accepted"] is True
    assert first["duplicate"] is False
    assert second["accepted"] is False
    assert second["duplicate"] is True
    assert second["key"] == "echo:m-1"
    assert isinstance(second["first_seen_at"], float)


def test_connector_inbound_rejects_missing_external_id() -> None:
    """缺 external_id 无法幂等，必须 400 —— 不能「帮它生成一个」（那样去重永远不生效）。"""
    client, _ = make_client()
    token = login(client)

    status, _, payload = client.request(
        "POST",
        "/connector/inbound",
        headers={"authorization": f"Bearer {token}"},
        body={"channel": "echo", "text": "没有 id"},
    )

    assert status == 400
    assert payload["error"]["code"] == "bad_request"
    assert "external_id" in payload["error"]["message"]


def test_connector_send_delivers() -> None:
    """正常投递：拿到通道侧 id，stats 记一次 sent。"""
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request(
        "POST", "/connector/send", headers=headers, body={"text": "收到"}
    )

    assert status == 200
    assert payload["ok"] is True
    assert payload["external_id"] == "echo-1"
    assert payload["attempts"] == 1
    assert payload["error_code"] is None
    assert payload["stats"]["sent"] == 1


def test_connector_send_failures_open_the_circuit() -> None:
    """连点三次失败 → 熔断打开；第四次 attempts=0、circuit_open，通道不再被调用。

    这是面板要演示的那条路径：没有它，「熔断」就只是文档里的一个词。
    """
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}

    failures = [
        client.request(
            "POST", "/connector/send", headers=headers, body={"text": "hi", "fail": True}
        )[2]
        for _ in range(3)
    ]
    opened = client.request(
        "POST", "/connector/send", headers=headers, body={"text": "hi", "fail": True}
    )[2]

    assert all(item["error_code"] == "channel_error" for item in failures)
    assert opened["ok"] is False
    assert opened["error_code"] == "circuit_open"
    assert opened["attempts"] == 0
    assert opened["circuit"] == "open"

    stats = client.request("GET", "/connector/stats", headers=headers)[2]
    channel = stats["channels"][0]
    assert channel["circuit"] == "open"
    assert channel["failed"] == 3
    assert channel["rejected"] == 1


def test_connector_reset_closes_the_circuit() -> None:
    """复位后立刻能再投 —— 换好密钥后没理由再等满 open_seconds。"""
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}
    for _ in range(3):
        client.request(
            "POST", "/connector/send", headers=headers, body={"text": "hi", "fail": True}
        )

    reset = client.request("POST", "/connector/reset", headers=headers, body={})[2]
    recovered = client.request(
        "POST", "/connector/send", headers=headers, body={"text": "hi", "fail": False}
    )[2]

    assert reset["stats"]["channels"][0]["circuit"] == "closed"
    assert recovered["ok"] is True
    assert recovered["circuit"] == "closed"


def test_connector_stats_shape() -> None:
    client, _ = make_client()
    token = login(client)
    client.request(
        "POST",
        "/connector/inbound",
        headers={"authorization": f"Bearer {token}"},
        body={"external_id": "m-stats", "text": "hi"},
    )

    status, _, payload = client.request(
        "GET", "/connector/stats", headers={"authorization": f"Bearer {token}"}
    )

    assert status == 200
    assert payload["inbound"] == {"accepted": 1, "duplicate": 0}
    assert payload["dedupe_size"] == 1
    assert [item["name"] for item in payload["channels"]] == ["echo"]


# ---------------------------------------------------------------- 真流式（SSE）


def _collect_messages(
    app: Any,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: Any = None,
) -> list[dict[str, Any]]:
    """把一次请求产生的 ASGI 消息**原样**收集起来。

    不能用上面的 ``Client``：它会把响应体拼成 bytes 再 ``json.loads``，而 SSE
    正文不是 JSON（是 ``event:`` / ``data:`` 的帧序列），直接扔掉反而看不到分帧。
    """
    raw = b"" if body is None else json.dumps(body).encode()
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": b"",
        "headers": [
            (k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()
        ],
    }
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": raw, "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    return sent


def test_legacy_stream_endpoint_points_at_sse() -> None:
    """聚合端点要如实指向真流式端点，别让调用方以为聚合就是流的全部。"""
    client, _ = make_client()
    token = login(client)

    status, _, payload = client.request(
        "POST",
        "/model/stream",
        headers={"authorization": f"Bearer {token}"},
        body={"model": "smart", "message": "数三个数"},
    )

    assert status == 200
    assert payload["streamed"] is False
    assert payload["sse_endpoint"] == "/model/stream/sse"
    assert payload["chunks"]


def test_sse_endpoint_emits_multiple_frames() -> None:
    """协议层：响应体必须是**多个** ``http.response.body`` 消息，而不是一个整包。

    这是「真流式」最直接的定义：ASGI 层看到 ≥2 个 ``more_body=True`` 的包。
    只断言内容正确是测不出来的——攒完再写内容也一样对。
    """
    client, bundle = make_client()
    token = login(client)

    sent = _collect_messages(
        bundle.app,
        "POST",
        "/model/stream/sse",
        headers={"authorization": f"Bearer {token}"},
        body={"model": "smart", "message": "数三个数", "delay_ms": 0},
    )

    start = next(m for m in sent if m["type"] == "http.response.start")
    response_headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in start["headers"]}
    assert response_headers["content-type"].startswith("text/event-stream")
    assert response_headers["cache-control"] == "no-cache"

    bodies = [m for m in sent if m["type"] == "http.response.body"]
    streaming = [m for m in bodies if m.get("more_body")]
    assert len(streaming) >= 3, f"只有 {len(streaming)} 个流式包，等于没推流"
    assert bodies[-1]["more_body"] is False

    text = b"".join(m["body"] for m in bodies).decode("utf-8")
    assert text.count("event: chunk") >= 3
    assert "event: done" in text
    assert "数三个数" in text
    # 每个事件都以空行结尾，否则客户端会把两个事件读成一个
    assert text.endswith("\n\n")


def test_sse_rejects_empty_message_before_streaming_starts() -> None:
    """参数错误必须**在发头之前**发现：头一发出去就再也改不了状态码了。"""
    client, _ = make_client()
    token = login(client)

    status, _, payload = client.request(
        "POST",
        "/model/stream/sse",
        headers={"authorization": f"Bearer {token}"},
        body={"model": "smart", "message": "   "},
    )

    assert status == 400
    assert payload["error"]["code"] == "bad_request"


def test_sse_frames_arrive_while_the_stream_is_still_running() -> None:
    """端到端时序：首片必须**远早于**末片到达。

    这条测的是宿主（``asgi_server``），不是 handler：它会攒完再写的话，所有块
    会几乎同时到达，差值趋近 0。协议层的测试证明不了这一点——ASGI 消息正确，
    宿主照样可以攒着不发。

    3 片 × 150ms 的间隔下，首片与末片应相差 300ms 以上；判定阈值取 200ms 留余量。
    """
    bundle = build(secret=SECRET)
    token = sign_token(SECRET, subject="alice", scopes=("chat",), expires_in=600)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.apex_app = bundle.app  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]

    payload = json.dumps({"model": "smart", "message": "数三个数", "delay_ms": 150}).encode()
    request = (
        b"POST /model/stream/sse HTTP/1.1\r\n"
        + f"Host: {host}:{port}\r\n".encode()
        + b"authorization: Bearer "
        + token.encode()
        + b"\r\ncontent-type: application/json\r\n"
        + b"content-length: "
        + str(len(payload)).encode()
        + b"\r\nconnection: close\r\n\r\n"
        + payload
    )

    chunks: list[tuple[float, bytes]] = []
    try:
        with socket.create_connection((host, port), timeout=15) as sock:
            sock.sendall(request)
            started = time.monotonic()
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append((time.monotonic() - started, data))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert chunks, "一个字节都没收到"
    first_at = next((at for at, data in chunks if b"event: chunk" in data), None)
    assert first_at is not None, "没有收到任何 chunk 事件"
    last_at = chunks[-1][0]
    assert last_at - first_at > 0.2, (
        f"首片与末片只差 {last_at - first_at:.3f}s —— 说明响应是攒完再写的，没真推流"
    )


# ---------------------------------------------------------------- 事件网关
def _sse_request(
    app: Any,
    path: str,
    *,
    query: str = "",
    headers: dict[str, str] | None = None,
    timeout: float = 0.3,
) -> tuple[int, dict[str, str], bytes]:
    """取 SSE 响应的头与已推出的字节。

    SSE 是**无限流**：直接 await app() 会挂死，所以到点就取消——拿到头和已推的
    帧已经足够断言了（这也证明它不是「攒完再写」）。
    """
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "query_string": query.encode("latin-1"),
        "headers": [
            (k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()
        ],
    }
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async def run() -> None:
        try:
            await asyncio.wait_for(app(scope, receive, send), timeout=timeout)
        except (TimeoutError, asyncio.TimeoutError):
            pass

    asyncio.run(run())
    start = next(m for m in sent if m["type"] == "http.response.start")
    response_headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in start["headers"]}
    payload = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], response_headers, payload


def test_events_publish_returns_offset_and_stats() -> None:
    """事件网关真的接进 demo 了：发布进总线、统计看得到、白名单拦得住。"""
    client, _ = make_client()
    token = login(client, scopes=["event:subscribe", "event:publish"])
    headers = {"authorization": f"Bearer {token}", "content-type": "application/json"}

    status, _, published = client.request(
        "POST",
        "/events/publish",
        headers=headers,
        body={"topic": "domain.order.created", "payload": {"id": "o-1"}},
    )
    assert status == 200, published
    assert published["offset"] == 1
    assert published["replay"] == "offset"

    status, _, stats = client.request(
        "GET", "/events/stats", headers={"authorization": f"Bearer {token}"}
    )
    assert status == 200
    assert stats["replay"] == "offset"
    assert stats["allowed_topics"] == ["domain.", "telemetry."]

    # 白名单外的主题：400，且 rejected 计数 +1
    status, _, error = client.request(
        "POST", "/events/publish", headers=headers, body={"topic": "internal.tool", "payload": {}}
    )
    assert status == 400
    assert "不允许" in error["error"]["message"]

    _, _, after = client.request(
        "GET", "/events/stats", headers={"authorization": f"Bearer {token}"}
    )
    assert after["rejected"] == 1


def test_events_subscribe_replays_history_then_live() -> None:
    """订阅先补课（历史 offset）再实时——「至少一次」靠的就是这一段。"""
    client, bundle = make_client()
    token = login(client, scopes=["event:subscribe", "event:publish"])
    headers = {"authorization": f"Bearer {token}", "content-type": "application/json"}
    client.request(
        "POST",
        "/events/publish",
        headers=headers,
        body={"topic": "domain.order.created", "payload": {"id": "o-1"}},
    )

    async def collect() -> list[bytes]:
        stream = bundle.events.stream(topics=("domain.order",), cursor=0)
        frames: list[bytes] = []
        try:
            # 第一帧来自补课：offset=1 是上一段发布的那条
            frames.append(await asyncio.wait_for(stream.__anext__(), timeout=1.0))
            # 这里**不能**用 client.request：它在内部 asyncio.run()，而我们已经
            # 在事件循环里了。走网关的同步 publish 一样会经过白名单与租户注入入口
            bundle.events.publish("domain.order.paid", {"id": "o-1"})
            frames.append(await asyncio.wait_for(stream.__anext__(), timeout=2.0))
        finally:
            await stream.aclose()
        return frames

    frames = asyncio.run(collect())

    assert frames[0].startswith(b"id: 1")
    assert b"domain.order.created" in frames[0]
    assert b"domain.order.paid" in frames[1]


def test_events_endpoint_headers_and_scope() -> None:
    """真端点的头与 scope：缺 event:subscribe 是 403，而不是一条空流。"""
    client, bundle = make_client()
    token = login(client, scopes=["event:subscribe"])

    status, headers, _ = _sse_request(
        bundle.app,
        "/events",
        query="topics=domain.order",
        headers={"authorization": f"Bearer {token}"},
    )
    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")
    assert headers["x-event-replay"] == "offset"
    assert headers["cache-control"] == "no-cache"

    weak = login(client, sub="bob", scopes=["chat"])
    status, _, _ = _sse_request(
        bundle.app,
        "/events",
        query="topics=domain.order",
        headers={"authorization": f"Bearer {weak}"},
    )
    assert status == 403


def test_events_rejects_bad_topic_before_headers() -> None:
    """非法 topic 必须在发头之前变成 400：头一发出就只剩空流了。"""
    client, bundle = make_client()
    token = login(client, scopes=["event:subscribe"])

    status, headers, payload = _sse_request(
        bundle.app,
        "/events",
        query="topics=internal.tool",
        headers={"authorization": f"Bearer {token}"},
    )

    assert status == 400
    assert headers["content-type"].startswith("application/json")
    assert b"bad_request" in payload


def test_agent_recall_picks_the_matching_message() -> None:
    """换个 query 命中另一条——这才叫检索，不是「取最近 N 条」。"""
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request(
        "POST", "/agent/recall", headers=headers, body={"query": "审计日志保留多久"}
    )

    assert status == 200
    assert payload["injected"] >= 1
    assert payload["hits"][0]["index"] == 2, "命中的应是「合规要求：审计日志保留 90 天」那条"
    assert payload["message"].startswith("【相关历史片段】")
    assert "审计日志保留 90 天" in payload["message"]
    assert "【早期对话摘要】" not in payload["message"], "注入的是原话，不是摘要"

    # 另一条查询：命中另一处，而不是同一批
    _, _, other = client.request(
        "POST", "/agent/recall", headers=headers, body={"query": "回滚预案是什么"}
    )
    assert other["hits"][0]["index"] != payload["hits"][0]["index"]


def test_agent_recall_returns_nothing_for_unrelated_query() -> None:
    """没命中是正常结果：大部分普通追问都不需要翻旧账。"""
    client, _ = make_client()
    token = login(client)

    status, _, payload = client.request(
        "POST",
        "/agent/recall",
        headers={"authorization": f"Bearer {token}"},
        body={"query": "今天晚上吃什么"},
    )

    assert status == 200
    assert payload["injected"] == 0
    assert payload["message"] is None
    assert payload["hits"] == []
    assert payload["note"]


def test_agent_recall_rejects_empty_query_and_bad_score() -> None:
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}

    status, _, _ = client.request("POST", "/agent/recall", headers=headers, body={"query": "  "})
    assert status == 400

    status, _, _ = client.request(
        "POST", "/agent/recall", headers=headers, body={"query": "x", "min_score": 3}
    )
    assert status == 400


# ------------------------------------------------------------------ 中间件
def _mw_client() -> tuple[Client, str]:
    """每次一个新 app：中间件的幂等表是进程内状态，跨用例共享会互相干扰。"""
    bundle = build(secret=SECRET, rate_limit=None)
    token = sign_token(SECRET, subject="alice", tenant="t1", scopes=("chat",))
    return Client(bundle.app), token


def test_middleware_chain_reports_declared_layers_and_order() -> None:
    """链要能自证：声明 10 层、实装 4 层、执行序把统一响应提到最前。"""
    client, token = _mw_client()
    status, _, payload = client.request(
        "GET", "/mw/chain", headers={"authorization": f"Bearer {token}"}
    )
    assert status == 200
    assert payload["declared"][0] == "trace_context"
    assert payload["declared"][-1] == "unified_response"
    assert len(payload["declared"]) == 10
    assert payload["layers"] == [
        "trace_context",
        "idempotency",
        "audit",
        "unified_response",
    ]
    assert payload["order"][0] == "unified_response"


def test_unified_response_wraps_demo_endpoint() -> None:
    client, token = _mw_client()
    status, headers, payload = client.request(
        "GET", "/mw/unified", headers={"authorization": f"Bearer {token}"}
    )
    assert status == 200
    assert payload["code"] == 0
    assert payload["message"] == "ok"
    assert payload["data"]["subject"] == "alice"
    # body 与响应头必须是同一个 trace id，否则排障时不知道该信哪个
    assert payload["trace_id"]
    assert headers["x-trace-id"] == payload["trace_id"]


def test_unified_response_leaves_legacy_endpoints_alone() -> None:
    """存量端点没被改形状——这是「按路径接管」的意义所在。"""
    client, token = _mw_client()
    status, _, payload = client.request(
        "GET", "/usage", headers={"authorization": f"Bearer {token}"}
    )
    assert status == 200
    assert "code" not in payload
    assert "totals" in payload


def test_auth_error_on_unified_path_is_also_wrapped() -> None:
    """Identity 层自己发出的 401 也要进统一体——证明包装在最外层。"""
    client, _ = _mw_client()
    status, _, payload = client.request("GET", "/mw/unified")
    assert status == 401
    assert payload["code"] == "missing_credential"
    assert payload["data"] is None


def test_idempotent_second_call_replays_without_executing() -> None:
    client, token = _mw_client()
    headers = {"authorization": f"Bearer {token}", "idempotency-key": "e2e-1"}
    first_status, _, first = client.request("POST", "/mw/idempotent", headers=headers)
    second_status, second_headers, second = client.request(
        "POST", "/mw/idempotent", headers=headers
    )
    assert first_status == second_status == 201
    assert first["data"]["serial"] == second["data"]["serial"]
    assert second_headers.get("x-idempotent-replay") == "true"
    # 业务只跑过一次：serial 是全局序号，第二次不该往上走
    assert first["data"]["serial"] >= 1


# ---------------------------------------------------------------- 执行重放（模型 tape）
def _replay_headers(client: Client) -> dict[str, str]:
    return {"authorization": f"Bearer {login(client)}"}


def test_replay_compare_records_plays_back_and_rejects_miss() -> None:
    """一次 compare 走完三步：录得下、放得回逐 chunk 一致、缺了就报错。"""
    client, _ = make_client()

    status, _, payload = client.request(
        "POST",
        "/agent/replay",
        headers=_replay_headers(client),
        body={"message": "把发布顺序讲一遍", "action": "compare"},
    )

    assert status == 200, payload
    record, play, miss = payload["steps"]
    assert record["action"] == "record"
    assert record["key"] and len(record["key"]) == 32
    assert record["chunks"] >= 2, "分片发送才能证明 tape 存的是完整 chunk 序列"
    assert record["stats"]["recorded"] == 1
    assert play["action"] == "play"
    assert play["matches_tape"] is True
    assert play["text"] == record["text"]
    assert play["stats"]["hits"] == 1, "回放必须命中 tape，且不得打真实 provider"
    assert play["stats"]["recorded"] == 0
    assert miss["action"] == "miss"
    assert miss["rejected"] is True
    assert miss["code"] == "TAPE_MISS"
    assert "tape 未命中" in miss["error"]
    assert payload["store"]["tapes"] == 1


def test_replay_tape_is_persisted_and_key_sorted() -> None:
    """tape 真落盘、按 key 排序——这两点决定它能不能进版本库 review。"""
    client, _ = make_client()
    headers = _replay_headers(client)
    for text in ("第一条", "第二条"):
        status, _, _ = client.request(
            "POST",
            "/agent/replay",
            headers=headers,
            body={"message": text, "action": "record"},
        )
        assert status == 200

    status, _, payload = client.request("GET", "/agent/replay/tapes", headers=headers)

    assert status == 200
    assert payload["count"] == 2
    assert payload["sorted_by_key"] is True
    assert payload["schema_version"] == 1
    keys = [tape["key"] for tape in payload["tapes"]]
    assert keys == sorted(keys)
    assert {tape["text"] for tape in payload["tapes"]} == {
        "[demo/tape] 收到：第一条",
        "[demo/tape] 收到：第二条",
    }


def test_replay_play_before_record_is_400() -> None:
    """还没录就放：报错并说清楚怎么做，而不是打真实模型。"""
    client, _ = make_client()

    status, _, payload = client.request(
        "POST",
        "/agent/replay",
        headers=_replay_headers(client),
        body={"message": "x", "action": "play"},
    )

    assert status == 400
    assert "先点一次 record" in payload["error"]["message"]


def test_replay_rejects_unknown_action() -> None:
    client, _ = make_client()

    status, _, payload = client.request(
        "POST",
        "/agent/replay",
        headers=_replay_headers(client),
        body={"message": "x", "action": "ff"},
    )

    assert status == 400
    assert payload["error"]["code"] == "bad_request"


def test_replay_needs_chat_scope() -> None:
    client, _ = make_client()
    token = login(client, scopes=["admin"])

    status, _, _ = client.request(
        "POST",
        "/agent/replay",
        headers={"authorization": f"Bearer {token}"},
        body={"message": "x"},
    )

    assert status == 403


def test_replay_play_unknown_request_is_400_tape_miss() -> None:
    """tape 里有别的记录、但这条没录过：400 TAPE_MISS，而不是 500。

    「请求不在 tape 里」是请求与固件不匹配，不是服务端故障——映射错了会把
    调用方引去查服务端日志，而它真正要做的是重录一条。
    """
    client, _ = make_client()
    headers = _replay_headers(client)
    status, _, _ = client.request(
        "POST", "/agent/replay", headers=headers, body={"message": "录过的一条", "action": "record"}
    )
    assert status == 200

    status, _, payload = client.request(
        "POST", "/agent/replay", headers=headers, body={"message": "没录过的一条", "action": "play"}
    )

    assert status == 400
    assert payload["error"]["code"] == "TAPE_MISS"
    assert "tape 未命中" in payload["error"]["message"]


# ---------------------------------------------------------------- 执行重放 A 层（序列对比）
def _sequence(client: Client, scenario: str) -> tuple[int, Any]:
    status, _, payload = client.request(
        "POST",
        "/agent/replay/sequence",
        headers=_replay_headers(client),
        body={"scenario": scenario},
    )
    return status, payload


def test_sequence_scenario_same_matches() -> None:
    client, _ = make_client()
    status, payload = _sequence(client, "same")

    assert status == 200
    assert payload["match"] is True
    assert payload["first_divergence"] is None
    assert (payload["base_len"], payload["actual_len"]) == (2, 2)


def test_sequence_scenario_mid_insertion_is_extra() -> None:
    """中段多调一个：一步探测要报 extra@1，而不是「该调 write 调了 now」。"""
    client, _ = make_client()
    status, payload = _sequence(client, "extra")

    assert status == 200
    assert payload["match"] is False
    diff = payload["first_divergence"]
    assert (diff["kind"], diff["index"]) == ("extra", 1)
    assert diff["expected"] is None
    assert diff["actual"]["name"] == "now"
    assert (payload["base_len"], payload["actual_len"]) == (2, 3)


def test_sequence_scenario_mid_deletion_is_missing() -> None:
    client, _ = make_client()
    status, payload = _sequence(client, "missing")

    assert status == 200
    assert payload["first_divergence"]["kind"] == "missing"
    assert payload["first_divergence"]["index"] == 1


def test_sequence_scenario_rename_is_name_changed() -> None:
    """等长换工具：等长时不探测（判断点 13）。"""
    client, _ = make_client()
    status, payload = _sequence(client, "rename")

    assert status == 200
    assert payload["match"] is False
    diff = payload["first_divergence"]
    assert diff["kind"] == "name_changed"
    assert (diff["expected"]["name"], diff["actual"]["name"]) == ("search", "fetch")


def test_sequence_scenario_arguments_reports_path() -> None:
    client, _ = make_client()
    status, payload = _sequence(client, "arguments")

    assert status == 200
    diff = payload["first_divergence"]
    assert diff["kind"] == "arguments_changed"
    assert diff["argument_diffs"][0]["path"] == "arguments.query"
    assert diff["argument_diffs"][0]["expected"] == "保留策略"
    assert diff["argument_diffs"][0]["actual"] == "保留多久"


def test_sequence_scenario_rejects_unknown() -> None:
    client, _ = make_client()
    status, payload = _sequence(client, "whatever")

    assert status == 400
    assert payload["error"]["code"] == "bad_request"


# ---------------------------------------------------------------- A2A（智能体间协议）
def _a2a_headers(client: Client) -> dict[str, str]:
    return {"authorization": f"Bearer {login(client)}"}


def test_a2a_card_is_a_plain_declaration() -> None:
    client, _ = make_client()
    headers = _a2a_headers(client)

    status, _, payload = client.request("GET", "/a2a/card", headers=headers)

    assert status == 200
    assert payload["name"] == "apexpilot-demo"
    assert payload["skills"][0]["id"] == "explain"
    # 纯声明：不能出现任何运行时字段，否则这个 card 就没法缓存
    assert "tasks" not in payload and "status" not in payload
    # 本批不做流式与推送，必须如实声明
    assert payload["capabilities"] == {"streaming": False, "pushNotifications": False}


def test_a2a_demo_complete_produces_model_artifact() -> None:
    """executor 真的调了一次模型：artifact 里应是 echo provider 的回显。"""
    client, _ = make_client()
    headers = _a2a_headers(client)

    status, _, payload = client.request(
        "POST",
        "/a2a/demo",
        headers=headers,
        body={"scenario": "complete", "text": "把发布顺序讲一遍"},
    )

    assert status == 200
    step = payload["steps"][0]
    assert step["state"] == "completed"
    task = step["task"]
    assert task["artifacts"][0]["name"] == "answer"
    assert "[demo/a2a] 收到：把发布顺序讲一遍" in task["artifacts"][0]["parts"][0]["text"]
    assert len(task["id"]) == 32


def test_a2a_demo_interactive_asks_then_completes() -> None:
    """input-required 那条消息必须是 agent 角色，且能靠 taskId 续上。"""
    client, _ = make_client()
    headers = _a2a_headers(client)

    status, _, payload = client.request(
        "POST", "/a2a/demo", headers=headers, body={"scenario": "interactive"}
    )

    assert status == 200
    first, second = payload["steps"]
    assert first["state"] == "input-required"
    asked = first["task"]["status"]["message"]
    assert asked["role"] == "agent"
    assert "要多详细" in asked["parts"][0]["text"]
    # 续跑后是同一个任务、同一 context
    assert second["state"] == "completed"
    assert second["task"]["id"] == first["task"]["id"]
    assert second["task"]["contextId"] == first["task"]["contextId"]


def test_a2a_demo_cancel_working_task() -> None:
    client, _ = make_client()
    headers = _a2a_headers(client)

    status, _, payload = client.request(
        "POST", "/a2a/demo", headers=headers, body={"scenario": "cancel"}
    )

    assert status == 200
    assert payload["steps"][0]["state"] == "canceled"


def test_a2a_demo_cancel_terminal_is_refused() -> None:
    """对已完成的取消必须报 -32002，而不是返回成功让客户端以为结果不会再有了。"""
    client, _ = make_client()
    headers = _a2a_headers(client)

    status, _, payload = client.request(
        "POST", "/a2a/demo", headers=headers, body={"scenario": "cancel-terminal"}
    )

    assert status == 200
    done, refused = payload["steps"]
    assert done["state"] == "completed"
    assert refused["code"] == -32002
    assert "取消没有意义" in refused["error"]


def test_a2a_rpc_speaks_jsonrpc() -> None:
    """真信封：请求体原样交给协议核心，错误码落在实现自定义区间。"""
    client, _ = make_client()
    headers = {**_a2a_headers(client), "content-type": "application/json"}

    status, _, payload = client.request(
        "POST",
        "/a2a/rpc",
        headers=headers,
        body={"jsonrpc": "2.0", "id": 42, "method": "tasks/get", "params": {"id": "nope"}},
    )

    assert status == 200
    assert payload["jsonrpc"] == "2.0"
    assert payload["id"] == 42
    assert payload["error"]["code"] == -32001


def test_a2a_rpc_round_trip_send_then_get() -> None:
    client, _ = make_client()
    headers = {**_a2a_headers(client), "content-type": "application/json"}

    _, _, sent = client.request(
        "POST",
        "/a2a/rpc",
        headers=headers,
        body={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "message/send",
            "params": {
                "message": {
                    "role": "user",
                    "parts": [{"kind": "text", "text": "讲讲发布顺序"}],
                    "messageId": "m-rpc-1",
                }
            },
        },
    )
    task_id = sent["result"]["id"]
    assert sent["result"]["status"]["state"] == "completed"

    _, _, fetched = client.request(
        "POST",
        "/a2a/rpc",
        headers=headers,
        body={"jsonrpc": "2.0", "id": 2, "method": "tasks/get", "params": {"id": task_id}},
    )

    assert fetched["result"]["id"] == task_id


def test_a2a_tasks_lists_recent() -> None:
    client, _ = make_client()
    headers = _a2a_headers(client)
    client.request("POST", "/a2a/demo", headers=headers, body={"scenario": "complete"})

    status, _, payload = client.request("GET", "/a2a/tasks", headers=headers)

    assert status == 200
    assert payload["count"] >= 1
    assert payload["tasks"][0]["status"]["state"] == "completed"


def test_a2a_needs_chat_scope() -> None:
    client, _ = make_client()
    token = login(client, scopes=["admin"])

    status, _, _ = client.request("GET", "/a2a/card", headers={"authorization": f"Bearer {token}"})

    assert status == 403


# ---------------------------------------------------------------- 单 Agent 运行
def test_agent_run_walks_tool_call_then_final() -> None:
    """一次 run 必须真的把工具调用走完：调一次工具、拿结果、再给最终答复。"""
    client, _ = make_client()
    token = login(client)

    status, _, payload = client.request(
        "POST",
        "/agent/run",
        headers={"authorization": f"Bearer {token}"},
        body={"text": "现在几点？"},
    )

    assert status == 200
    # 第一轮发起调用、第二轮据结果作答
    assert payload["steps"] == 2
    assert len(payload["tools"]) == 1
    assert payload["tools"][0]["ok"] is True
    assert payload["tools"][0]["call_id"] == "call-demo-1"
    assert payload["text"].startswith("[demo/agent] 工具返回：")
    # 工具真执行了：回灌的内容是 RFC3339 时间，不是空串
    assert "T" in str(payload["tools"][0]["value"])

    kinds = [event["type"] for event in payload["events"]]
    # 每轮都以 model_start 开头，最后一条是 final
    assert kinds[0] == "model_start"
    assert "tool_call" in kinds
    assert "tool_result" in kinds
    assert kinds[-1] == "final"

    # 事件里带上「调了哪个工具、参数是什么」：面板据此显示 demo.clock，
    # 而不是只有一句「第 1 轮 tool_call」（AgentEvent.tool_call 的接线点）
    call_event = next(event for event in payload["events"] if event["type"] == "tool_call")
    assert call_event["tool_name"] == "demo.clock"
    assert call_event["tool_arguments"] == {}
    # usage 按轮计量，两轮各一份
    assert payload["usage"]["total"] > 0


def test_agent_run_budget_is_per_request() -> None:
    """max_steps=1 只够发起调用、不够拿最终答复，必须报错而不是静默返回半截。"""
    client, _ = make_client()
    token = login(client)

    status, _, payload = client.request(
        "POST",
        "/agent/run",
        headers={"authorization": f"Bearer {token}"},
        body={"text": "现在几点？", "max_steps": 1},
    )

    assert status == 400
    error = payload["error"] if isinstance(payload.get("error"), dict) else payload
    assert error["code"] == "AGENT_BUDGET_EXCEEDED"
    assert "1 轮内未收敛" in error["message"]

    # 上一次的失败不该污染下一次：默认预算仍是 4
    status, _, payload = client.request(
        "POST",
        "/agent/run",
        headers={"authorization": f"Bearer {token}"},
        body={"text": "现在几点？"},
    )
    assert status == 200
    assert payload["steps"] == 2


def test_agent_run_needs_chat_scope_and_text() -> None:
    client, _ = make_client()
    other = login(client, scopes=["admin"])

    status, _, _ = client.request(
        "POST",
        "/agent/run",
        headers={"authorization": f"Bearer {other}"},
        body={"text": "hi"},
    )
    assert status == 403

    token = login(client)
    status, _, _ = client.request(
        "POST", "/agent/run", headers={"authorization": f"Bearer {token}"}, body={"text": "  "}
    )
    assert status == 400


# ---------------------------------------------------------------- 会话与消息（chat）
def _auth(token: str) -> dict[str, str]:
    return {"authorization": f"Bearer {token}"}


def test_chat_create_and_list() -> None:
    client, _ = make_client()
    token = login(client)

    status, _, created = client.request(
        "POST", "/chat/conversations", headers=_auth(token), body={"title": "发布流程"}
    )
    assert status == 200
    assert created["seq"] == 0
    assert created["title"] == "发布流程"

    status, _, listed = client.request("GET", "/chat/conversations", headers=_auth(token))
    assert status == 200
    assert listed["count"] == 1
    assert listed["conversations"][0]["id"] == created["id"]


def test_chat_turn_appends_user_then_assistant() -> None:
    """一轮对话落两条：用户那句先落（模型挂了也不丢输入），答复只在流跑完时落。"""
    client, _ = make_client()
    token = login(client)
    _, _, created = client.request(
        "POST", "/chat/conversations", headers=_auth(token), body={"title": "t"}
    )
    conversation_id = created["id"]

    status, _, payload = client.request(
        "POST",
        f"/chat/conversations/{conversation_id}/turn",
        headers=_auth(token),
        body={"text": "现在几点？"},
    )

    assert status == 200
    kinds = [event["kind"] for event in payload["events"]]
    assert kinds[0] == "user_appended"
    assert kinds[-1] == "assistant_appended"
    assert "agent_event" in kinds

    messages = payload["page"]["messages"]
    assert [message["role"] for message in messages] == ["user", "assistant"]
    assert messages[0]["text"] == "现在几点？"
    # agent 真的调了工具：答复里带工具返回
    assert "工具返回" in messages[1]["text"]
    assert [message["seq"] for message in messages] == [1, 2]


def test_chat_pagination_uses_seq_cursor() -> None:
    client, _ = make_client()
    token = login(client)
    _, _, created = client.request("POST", "/chat/conversations", headers=_auth(token), body={})
    conversation_id = created["id"]
    for index in range(12):  # 每轮 2 条 → 24 条
        client.request(
            "POST",
            f"/chat/conversations/{conversation_id}/turn",
            headers=_auth(token),
            body={"text": f"第 {index} 句"},
        )

    _, _, first = client.request(
        "GET",
        f"/chat/conversations/{conversation_id}/messages?limit=10",
        headers=_auth(token),
    )
    assert [message["seq"] for message in first["messages"]] == list(range(1, 11))
    assert first["next_after"] == 10
    assert first["has_more"] is True

    _, _, second = client.request(
        "GET",
        f"/chat/conversations/{conversation_id}/messages?limit=10&after_seq=10",
        headers=_auth(token),
    )
    assert [message["seq"] for message in second["messages"]] == list(range(11, 21))
    assert second["has_more"] is True


def test_chat_foreign_conversation_is_404_not_403() -> None:
    """403 等于承认「这个 id 存在但无权」，那就是个可枚举的接口。"""
    client, _ = make_client()
    alice = login(client, sub="alice")
    bob = login(client, sub="bob")
    _, _, created = client.request("POST", "/chat/conversations", headers=_auth(alice), body={})
    conversation_id = created["id"]

    status, _, _ = client.request(
        "GET", f"/chat/conversations/{conversation_id}/messages", headers=_auth(bob)
    )
    assert status == 404

    status, _, _ = client.request(
        "POST",
        f"/chat/conversations/{conversation_id}/turn",
        headers=_auth(bob),
        body={"text": "插一句"},
    )
    assert status == 404


def test_chat_rejects_bad_limit_and_missing_conversation() -> None:
    client, _ = make_client()
    token = login(client)
    _, _, created = client.request("POST", "/chat/conversations", headers=_auth(token), body={})
    conversation_id = created["id"]

    status, _, _ = client.request(
        "GET",
        f"/chat/conversations/{conversation_id}/messages?limit=999",
        headers=_auth(token),
    )
    assert status == 400

    status, _, _ = client.request(
        "GET", "/chat/conversations/conv-nope/messages", headers=_auth(token)
    )
    assert status == 404


def test_chat_needs_chat_scope() -> None:
    client, _ = make_client()
    other = login(client, scopes=["admin"])

    status, _, _ = client.request("GET", "/chat/conversations", headers=_auth(other))

    assert status == 403


# ---------------------------------------------------------------- 事件的显式 kind
def test_events_publish_accepts_an_explicit_kind() -> None:
    """声明成 telemetry 的 domain 主题：走「最多一次」，而不是靠命名约定。"""
    client, _ = make_client()
    token = login(client, scopes=["event:publish"])

    status, _, payload = client.request(
        "POST",
        "/events/publish",
        headers={"authorization": f"Bearer {token}"},
        body={"topic": "domain.order", "payload": {"id": "o-1"}, "kind": "telemetry"},
    )

    assert status == 200
    assert payload["kind"] == "telemetry"


def test_events_publish_without_kind_stays_undeclared() -> None:
    client, _ = make_client()
    token = login(client, scopes=["event:publish"])

    status, _, payload = client.request(
        "POST",
        "/events/publish",
        headers={"authorization": f"Bearer {token}"},
        body={"topic": "domain.order", "payload": {}},
    )

    assert status == 200
    assert payload["kind"] is None, "不声明就该是 null，让前缀规则接管"


def test_events_publish_rejects_an_unknown_kind() -> None:
    client, _ = make_client()
    token = login(client, scopes=["event:publish"])

    status, _, _ = client.request(
        "POST",
        "/events/publish",
        headers={"authorization": f"Bearer {token}"},
        body={"topic": "domain.order", "payload": {}, "kind": "urgent"},
    )

    assert status == 400


# ---------------------------------------------------------------- 内核与工具面板
def test_kernel_instance_isolation_reports_six_containers() -> None:
    """六类容器逐项独立。任何一项漏了，多应用同进程就会互相串状态。"""
    client, _ = make_client()
    token = login(client)

    status, _, payload = client.request(
        "POST", "/kernel/instance-isolation", headers={"authorization": f"Bearer {token}"}
    )

    assert status == 200, payload
    containers = {check["container"] for check in payload["checks"]}
    assert containers == {
        "tool_registry",
        "event_bus",
        "policy",
        "task_queue",
        "model_cache",
        "modules",
    }
    # 任何一项漏都不是「部分可用」——多应用同进程的前提就是全隔离
    assert payload["isolated"] is True
    assert all(check["isolated"] for check in payload["checks"])
    assert len(payload["apps"]) == 2
    assert payload["apps"][0] != payload["apps"][1]


def test_kernel_app_factory_rejects_restart_and_invalid_settings() -> None:
    """生命周期最容易错的是「停了还能再起」：那会拿着半拆的容器继续跑。"""
    client, _ = make_client()
    token = login(client)

    status, _, payload = client.request(
        "POST", "/kernel/app-factory", headers={"authorization": f"Bearer {token}"}
    )

    assert status == 200, payload
    steps = {step["step"]: step for step in payload["steps"]}
    assert steps["startup"]["state"] == "running"
    assert steps["shutdown"]["state"] == "stopped"
    assert payload["restart_rejected"] is True
    assert "AppStateError" in steps["restart"]["error"]
    assert payload["settings_invalid_rejected"] is True
    assert "SettingsError" in steps["invalid-settings"]["error"]


def test_agent_tool_schema_generates_and_enforces() -> None:
    """Schema 生成对了、非法参数被挡住——这两件事要在同一处看得见。"""
    client, _ = make_client()
    token = login(client)

    status, _, payload = client.request(
        "POST", "/agent/tool-schema", headers={"authorization": f"Bearer {token}"}
    )

    assert status == 200, payload
    params = payload["schema"]["parameters"]
    assert params["required"] == ["text"]
    assert params["additionalProperties"] is False
    assert params["properties"]["times"]["type"] == "integer"
    assert payload["accepted"] == {"text": "hi", "times": 2}
    # 字符串 "2" 不做隐式转换：必须被挡，且错误里指出是哪个字段
    assert payload["rejected_ok"] is True
    assert "ToolArgumentError" in payload["rejected"]
    assert "times" in payload["rejected"]


def test_kernel_instance_isolation_accepts_more_instances() -> None:
    """三个实例时六项仍全隔离：多一个实例不该改变结论（也不该退化）。"""
    client, _ = make_client()
    token = login(client)

    status, _, payload = client.request(
        "POST",
        "/kernel/instance-isolation",
        body={"app_count": 3},
        headers={"authorization": f"Bearer {token}"},
    )

    assert status == 200, payload
    assert payload["app_count"] == 3
    assert len(payload["apps"]) == 3
    assert payload["isolated"] is True


def test_agent_tool_schema_uses_given_inputs() -> None:
    """面板输入是真实参数：换 text / times 后校验用的就是新值。"""
    client, _ = make_client()
    token = login(client)

    status, _, payload = client.request(
        "POST",
        "/agent/tool-schema",
        body={"text": "你好", "times": 3},
        headers={"authorization": f"Bearer {token}"},
    )

    assert status == 200, payload
    assert payload["accepted"] == {"text": "你好", "times": 3}
    assert "times" in payload["rejected"]


# ---------------------------------------------------------------- 审批中断：批准只算一次
def test_agent_resume_runs_approval_once_and_proves_it() -> None:
    """中断 → 等批 → 恢复 → 再恢复被拒，副作用只发生一次。

    这个端点证明的是三件事，缺一件都等于没验证：
      ① 没批之前真的没执行
      ② 批了之后真的执行了（批准人透传）
      ③ 同一个批准恢复第二次真的被拒（不是「大概率」）
    """
    client, _ = make_client()
    token = login(client)

    status, _, payload = client.request(
        "POST",
        "/agent/resume",
        headers={"authorization": f"Bearer {token}"},
        body={"approver": "alice", "target": "prod.yaml"},
    )

    assert status == 200
    assert payload["interrupted"]["status"] == "interrupted"
    assert payload["interrupted"]["node"] == "gate"
    assert [item["node_id"] for item in payload["waiting"]] == ["gate"]
    assert payload["waiting"][0]["status"] == "pending"

    assert payload["resumed"]["status"] == "done"
    assert payload["resumed"]["committed"] is True
    assert payload["resumed"]["committed_by"] == "alice"

    assert payload["resume_again"]["rejected"] is True
    assert payload["resume_again"]["type"] == "AlreadyResumedError"
    assert payload["side_effects"]["commit_executions"] == 1
    assert [item["step"] for item in payload["timeline"]] == ["draft", "gate", "commit"]


def test_agent_resume_needs_credential() -> None:
    client, _ = make_client()
    status, _, _ = client.request("POST", "/agent/resume", body={})
    assert status in {401, 403}


# ---------------------------------------------------------------- 角色协作编排
def test_app_orchestrate_group_turns_roles_alternate() -> None:
    """max_turns 是发言次数上限，角色按顺序轮流，且不共享 messages。"""
    client, _ = make_client()
    token = login(client)

    status, _, payload = client.request(
        "POST",
        "/app/orchestrate",
        headers={"authorization": f"Bearer {token}"},
        body={"topic": "把可观测性补齐", "max_turns": 4},
    )

    assert status == 200
    assert payload["mode"] == "group"
    assert payload["participants"] == ["产品", "架构"]
    assert len(payload["transcript"]) == 4
    assert payload["transcript"][0].startswith("[产品]")
    assert payload["transcript"][1].startswith("[架构]")
    assert payload["transcript"][2].startswith("[产品]")
    assert "【已有发言】" in payload["transcript"][1]


def test_app_orchestrate_rejects_empty_topic() -> None:
    client, _ = make_client()
    token = login(client)
    status, _, payload = client.request(
        "POST",
        "/app/orchestrate",
        headers={"authorization": f"Bearer {token}"},
        body={"topic": "   "},
    )
    assert status == 400
    assert "topic" in payload["error"]["message"]


# -------------------------------------------------- 模型网关 × Agent（provider_for）
def test_governed_agent_bills_and_hides_vendor_name() -> None:
    """``/model/governed`` 的证据链：对外报路由名、供应商名不外泄、账本真的涨了。

    只断言「返回了一段文本」证明不了任何事——那和直接调 provider 长得一模一样。
    真正要看见的是 **账本前后差**：它才是「agent 的模型调用也进了网关」的唯一证据。
    """
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}

    _, _, quota = client.request("GET", "/model/quota", headers=headers)
    before = {item["name"]: item["used"] for item in quota["limits"]}

    status, _, payload = client.request(
        "POST", "/model/governed", headers=headers, body={"model": "smart", "message": "你好"}
    )

    assert status == 200, payload
    assert payload["model"] == "smart"  # 路由名：调用方看到的名字
    assert payload["vendor_model"] == "demo/smart"  # 供应商名只在装配侧可见
    assert payload["text"]
    assert payload["usage"]["total_tokens"] > 0

    daily = next(item for item in payload["ledger"] if item["name"] == "daily")
    assert daily["delta"] == payload["usage"]["total_tokens"]
    assert daily["after"] == before["daily"] + daily["delta"]


def test_governed_agent_rejects_premium_without_scope() -> None:
    """缺 scope 时 403 原样回到调用方——不被 agent 当成工具失败吞掉后继续跑。"""
    client, _ = make_client()
    token = login(client)  # 默认 scopes 只有 chat，没有 model:premium
    status, _, _ = client.request(
        "POST",
        "/model/governed",
        headers={"authorization": f"Bearer {token}"},
        body={"model": "premium", "message": "你好"},
    )
    assert status == 403


def test_governed_agent_rejects_unknown_route_and_empty_message() -> None:
    """两条装配期就该拒绝的路径：路由名拼错、消息为空。"""
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}

    status, _, _ = client.request(
        "POST", "/model/governed", headers=headers, body={"model": "nope", "message": "你好"}
    )
    assert status == 404

    status, _, _ = client.request(
        "POST", "/model/governed", headers=headers, body={"model": "smart", "message": "  "}
    )
    assert status == 400


# ------------------------------------------- 内置 OpenAI 协议适配器（装配自检）
def test_openai_compat_probe_reports_assembly_without_network() -> None:
    """协议适配器的自检端点：验证装配与归属，且**如实说明没发真实请求**。"""
    client, _ = make_client()
    token = login(client)
    status, _, payload = client.request(
        "POST",
        "/model/openai-compat/probe",
        headers={"authorization": f"Bearer {token}"},
        body={
            "model": "deepseek-chat",
            "base_url": "https://api.deepseek.com",
            "vendor": "deepseek",
        },
    )

    assert status == 200, payload
    assert payload["model_id"] == "deepseek:deepseek-chat"  # vendor 参与计量归属
    assert payload["capabilities"]["supports_tools"] is True
    # 不假装多模态：适配器会丢弃图片块，声明 True 会让上层误以为传过去了
    assert payload["capabilities"]["supports_vision"] is False
    assert payload["configured"] is False  # demo 环境没有 OPENAI_API_KEY
    assert "未发真实请求" in payload["note"]


def test_openai_compat_probe_rejects_bad_input() -> None:
    """两条装配期就该拒绝的路径：空 model、没有 scheme 的 base_url。"""
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}

    status, _, _ = client.request(
        "POST", "/model/openai-compat/probe", headers=headers, body={"model": "  "}
    )
    assert status == 400

    status, _, _ = client.request(
        "POST",
        "/model/openai-compat/probe",
        headers=headers,
        body={"base_url": "api.deepseek.com"},
    )
    assert status == 400


# ------------------------------------------ 内置 Anthropic 协议适配器（装配自检）
def test_anthropic_probe_echoes_required_max_tokens() -> None:
    """max_tokens 是这个协议的必填字段：面板必须看到它真的被带上了。"""
    client, _ = make_client()
    token = login(client)
    status, _, payload = client.request(
        "POST",
        "/model/anthropic/probe",
        headers={"authorization": f"Bearer {token}"},
        body={"model": "claude-3-5-sonnet-latest", "vendor": "acme", "max_tokens": 1024},
    )

    assert status == 200, payload
    assert payload["model_id"] == "acme:claude-3-5-sonnet-latest"
    assert payload["max_tokens"] == 1024
    assert payload["capabilities"]["supports_tools"] is True
    assert payload["capabilities"]["supports_vision"] is False
    assert payload["configured"] is False  # demo 环境没有 ANTHROPIC_API_KEY
    assert "未发真实请求" in payload["note"]


def test_anthropic_probe_rejects_bad_input() -> None:
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}

    status, _, _ = client.request(
        "POST", "/model/anthropic/probe", headers=headers, body={"model": "  "}
    )
    assert status == 400

    status, _, _ = client.request(
        "POST", "/model/anthropic/probe", headers=headers, body={"max_tokens": 0}
    )
    assert status == 400


# ------------------------------------------------- MCP 客户端（真跑，不是自检）
def test_mcp_client_probe_really_calls_stdio_server() -> None:
    """MCP 客户端探针**真的**起了进程、走完握手与一次 tools/call。

    和两个模型探针的区别值得钉住：``output`` 必须是内联 server 真返回的那句话。
    如果端点改回「返回固定字符串」也能过，那它就悄悄退化成自检了。
    """
    client, _ = make_client()
    token = login(client)
    status, _, payload = client.request(
        "POST",
        "/mcp/client/probe",
        headers={"authorization": f"Bearer {token}"},
        body={"text": "你好 MCP"},
    )

    assert status == 200, payload
    assert payload["transport"] == "stdio"
    assert payload["server"] == "inline-echo"
    assert payload["tools"] == ["echo"]
    assert payload["input"] == "你好 MCP"
    # 真往返的产物：写死字符串给不出这个值
    assert payload["output"] == "echo: 你好 MCP"
    assert "真跑" in payload["note"]


# ---------------------------------------------------------------- 观测与审计（Q-24 / Q-25）
def test_metrics_are_off_until_the_hook_is_set() -> None:
    """未设钩子 = 零开销：record 成功但样本恒为空。这是「默认关」的唯一可信证明。"""
    client, _ = make_client()
    headers = {"authorization": f"Bearer {login(client)}"}

    status, _, payload = client.request("GET", "/metrics/state", headers=headers)
    assert status == 200
    assert payload["enabled"] is False
    assert payload["samples"] == []
    assert len(payload["standard"]) == 11  # 标准名表随面板一起暴露

    status, _, payload = client.request(
        "POST", "/metrics/record", headers=headers, body={"name": "llm_tokens", "value": 10}
    )
    assert status == 200
    assert payload["samples"] == []  # 没记账


def test_metrics_record_aggregates_once_the_hook_is_set() -> None:
    client, _ = make_client()
    headers = {"authorization": f"Bearer {login(client)}"}

    client.request("POST", "/metrics/hook", headers=headers, body={"enabled": True})
    for _ in range(2):
        status, _, payload = client.request(
            "POST", "/metrics/record", headers=headers, body={"name": "llm_tokens", "value": 7}
        )
        assert status == 200

    assert payload["enabled"] is True
    counter = [item for item in payload["samples"] if item["name"] == "llm_tokens"]
    assert counter and counter[0]["value"] == 14  # 2 × 7
    assert any(item["name"] == "api_latency" for item in payload["samples"])


def test_metrics_stop_growing_when_the_hook_is_detached() -> None:
    client, _ = make_client()
    headers = {"authorization": f"Bearer {login(client)}"}

    client.request("POST", "/metrics/hook", headers=headers, body={"enabled": True})
    client.request(
        "POST", "/metrics/record", headers=headers, body={"name": "llm_tokens", "value": 5}
    )
    client.request("POST", "/metrics/hook", headers=headers, body={"enabled": False})
    _, _, payload = client.request(
        "POST", "/metrics/record", headers=headers, body={"name": "llm_tokens", "value": 5}
    )

    assert payload["enabled"] is False
    # 关掉钩子 = 不再累积，但已有聚合值保留（面板要能回看，不能一关就清零）
    counter = [item for item in payload["samples"] if item["name"] == "llm_tokens"]
    assert counter and counter[0]["value"] == 5  # 没有变成 10


def test_audit_emit_records_event_and_drops_sensitive_keys() -> None:
    """审计里出现 access_token 就是二次泄漏；credential_id 这类引用键要保留。"""
    client, _ = make_client()
    headers = {"authorization": f"Bearer {login(client)}"}

    status, _, payload = client.request(
        "POST", "/audit/emit", headers=headers, body={"action": "authz.denied", "outcome": "deny"}
    )
    assert status == 200
    event = payload["event"]
    assert event["action"] == "authz.denied"
    assert event["outcome"] == "deny"
    assert event["actor"]["subject_id"]
    assert "access_token" not in event["extra"]
    assert event["extra"].get("credential_id") == "cred-demo-1"

    status, _, state = client.request("GET", "/audit/state", headers=headers)
    assert status == 200
    assert len(state["required"]) == 10
    assert state["recent"][-1]["action"] == "authz.denied"


def test_audit_rejects_unknown_action() -> None:
    client, _ = make_client()
    headers = {"authorization": f"Bearer {login(client)}"}

    status, _, payload = client.request(
        "POST", "/audit/emit", headers=headers, body={"action": "whatever.happened"}
    )

    assert status == 400
    assert payload["error"]["code"] == "audit_contract_invalid"
    assert "action" in json.dumps(payload, ensure_ascii=False)


# ---------------------------------------------------------------- 韧性（Q-15）
def test_resilience_state_exposes_policy_and_live_breakers() -> None:
    """配置与实时状态同屏：阈值是 3、现在是否 open，一眼能对上。"""
    client, _ = make_client()
    headers = {"authorization": f"Bearer {login(client)}"}

    status, _, payload = client.request("GET", "/model/resilience/state", headers=headers)

    assert status == 200
    routes = {item["name"]: item for item in payload["routes"]}
    flaky = routes["flaky"]
    assert flaky["fallbacks"] == ["smart"]
    assert flaky["retry"]["max_attempts"] == 2
    assert flaky["breaker"]["failure_threshold"] == 3
    assert routes["smart"]["retry"] is None  # 其它路由保持"不重试不降级"
    assert routes["smart"]["breaker"] is None
    assert payload["breakers"] == {}  # 还没失败过，内存存储里没有 key


def test_resilience_retry_recovers_on_the_same_route() -> None:
    """坏 1 次 → 重试成功，**不降级**（text 仍是 flaky 自己的）。"""
    client, _ = make_client()
    headers = {"authorization": f"Bearer {login(client)}"}
    client.request("POST", "/model/resilience/flaky", headers=headers, body={"fails": 1})

    status, _, payload = client.request(
        "POST", "/model/resilience/try", headers=headers, body={"route": "flaky"}
    )

    assert status == 200
    assert payload["ok"] is True
    assert "flaky-echo" in payload["text"]  # 主路由答的
    assert payload["flaky"]["calls"] == 2  # 失败 1 + 成功 1
    assert payload["flaky"]["fails_left"] == 0


def test_resilience_fails_over_to_backup_after_retry_exhausted() -> None:
    """一直坏 → 重试耗尽 → 降级到 smart；flaky 真实调了 3 次（首发 + 2 重试）。"""
    client, _ = make_client()
    headers = {"authorization": f"Bearer {login(client)}"}
    client.request("POST", "/model/resilience/flaky", headers=headers, body={"fails": 99})

    status, _, payload = client.request(
        "POST", "/model/resilience/try", headers=headers, body={"route": "flaky"}
    )

    assert status == 200
    assert payload["ok"] is True
    assert "demo/smart" in payload["text"]  # 备用路由答的
    assert payload["flaky"]["calls"] == 3
    # 3 次失败达到阈值 → flaky 的熔断器已经打开
    assert payload["breakers"]["demo/flaky"]["state"] == "open"


def test_resilience_breaker_open_skips_the_provider() -> None:
    """熔断打开后再调：直接走降级，flaky 一次都不碰（这就是"快速失败"）。"""
    client, _ = make_client()
    headers = {"authorization": f"Bearer {login(client)}"}
    client.request("POST", "/model/resilience/flaky", headers=headers, body={"fails": 99})

    first = client.request(
        "POST", "/model/resilience/try", headers=headers, body={"route": "flaky"}
    )[2]
    assert first["breakers"]["demo/flaky"]["state"] == "open"
    calls_after_open = first["flaky"]["calls"]

    second = client.request(
        "POST", "/model/resilience/try", headers=headers, body={"route": "flaky"}
    )[2]

    assert second["ok"] is True
    assert "demo/smart" in second["text"]
    assert second["flaky"]["calls"] == calls_after_open  # 没触网


# ---------------------------------------------------------------- 细粒度权限（Q-17）
def test_rbac_state_shows_roles_assignments_and_effective_capabilities() -> None:
    client, _ = make_client()
    headers = {"authorization": f"Bearer {login(client, sub='alice')}"}

    status, _, payload = client.request("GET", "/rbac/state", headers=headers)

    assert status == 200
    assert payload["tenant"] == "demo"
    assert payload["subject_roles"] == ["viewer"]
    # 展开继承链后的实际能力（viewer 只有两条）
    assert payload["subject_capabilities"] == ["doc:read", "knowledge:read"]
    assert {item["name"] for item in payload["roles"]} == {"viewer", "editor", "admin"}
    editor = next(item for item in payload["roles"] if item["name"] == "editor")
    assert editor["inherits"] == "viewer"
    assert {item["name"] for item in payload["policies"]} == {
        "no-delete-in-demo",
        "own-docs-only",
    }


def test_rbac_check_denies_missing_capability_without_leaking_resource() -> None:
    client, _ = make_client()
    headers = {"authorization": f"Bearer {login(client, sub='alice')}"}

    status, _, payload = client.request(
        "POST", "/rbac/check", headers=headers, body={"resource": "doc", "verb": "write"}
    )

    assert status == 200
    assert payload["effect"] == "deny"
    assert payload["reason_code"] == "insufficient_capability"
    assert payload["reason"] == "doc:write"  # 只有 capability，没有资源 id


def test_rbac_policy_denies_even_when_the_role_grants_it() -> None:
    """bob 是 admin（有 doc:delete），但 deny 策略仍然把它按住——这就是「与」关系。"""
    client, _ = make_client()
    headers = {"authorization": f"Bearer {login(client, sub='bob')}"}

    _, _, payload = client.request(
        "POST", "/rbac/check", headers=headers, body={"resource": "doc", "verb": "delete"}
    )

    assert payload["effect"] == "deny"
    assert payload["reason_code"] == "policy_denied"
    assert payload["matched"] == ["no-delete-in-demo"]
    assert "admin" in payload["roles"]


def test_rbac_owner_only_policy_allows_own_resource_and_blocks_others() -> None:
    client, _ = make_client()
    headers = {"authorization": f"Bearer {login(client, sub='bob')}"}

    _, _, mine = client.request(
        "POST",
        "/rbac/check",
        headers=headers,
        body={"resource": "doc", "verb": "write", "owner": "bob"},
    )
    assert mine["effect"] == "allow"
    assert mine["policy_effect"] == "allow"

    _, _, others = client.request(
        "POST",
        "/rbac/check",
        headers=headers,
        body={"resource": "doc", "verb": "write", "owner": "alice"},
    )
    assert others["effect"] == "deny"
    assert others["reason_code"] == "policy_denied"  # 不是 insufficient：能力是有的


def test_rbac_assign_requires_user_admin_capability() -> None:
    """alice 只有 viewer：改分配直接被 403，不允许给自己提权。"""
    client, _ = make_client()
    headers = {"authorization": f"Bearer {login(client, sub='alice')}"}

    status, _, payload = client.request(
        "POST",
        "/rbac/assign",
        headers=headers,
        body={"subject": "alice", "roles": ["admin"]},
    )

    assert status == 403
    assert payload["error"]["code"] == "insufficient_capability"


def test_rbac_assign_takes_effect_immediately() -> None:
    """bob（admin）把 alice 提到 editor：下一次 check 立刻能写自己的文档。"""
    client, _ = make_client()
    bob = {"authorization": f"Bearer {login(client, sub='bob')}"}

    status, _, granted = client.request(
        "POST", "/rbac/assign", headers=bob, body={"subject": "alice", "roles": ["editor"]}
    )
    assert status == 200
    # 继承：editor 自动带上 viewer 的两条 capability
    assert granted["capabilities"] == ["doc:read", "doc:write", "knowledge:read"]

    alice = {"authorization": f"Bearer {login(client, sub='alice')}"}
    _, _, check = client.request(
        "POST",
        "/rbac/check",
        headers=alice,
        body={"resource": "doc", "verb": "write", "owner": "alice"},
    )
    assert check["effect"] == "allow"


# ---------------------------------------------------------------- WebSocket 传输（Q-16）
class _WsSession:
    """最小 ASGI websocket 会话。demo 的 WS 端点走 ``bundle.websocket``。"""

    def __init__(self, app: Any, scope: dict[str, Any]) -> None:
        self.app = app
        self.scope = scope
        self.sent: list[dict[str, Any]] = []
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._task: Any = None

    async def start(self) -> "_WsSession":
        self._task = asyncio.create_task(self.app(self.scope, self._receive, self._send))
        return self

    async def push(self, text: str) -> None:
        await self._queue.put({"type": "websocket.receive", "text": text})

    async def _receive(self) -> dict[str, Any]:
        return await self._queue.get()

    async def _send(self, message: dict[str, Any]) -> None:
        self.sent.append(message)

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except (asyncio.CancelledError, Exception):
            pass

    def frames(self) -> list[dict[str, Any]]:
        return [
            json.loads(item["text"]) for item in self.sent if item.get("type") == "websocket.send"
        ]

    def closes(self) -> list[dict[str, Any]]:
        return [item for item in self.sent if item.get("type") == "websocket.close"]

    def accepted(self) -> bool:
        return any(item.get("type") == "websocket.accept" for item in self.sent)

    async def wait_for(self, predicate: Any, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            await asyncio.sleep(0.005)
        raise AssertionError(f"超时；帧={self.frames()} 原始={self.sent}")


def _publish_demo(client: Any, headers: dict[str, str], index: int) -> None:
    client.request(
        "POST",
        "/events/publish",
        headers=headers,
        body={"topic": "domain.demo", "payload": {"i": index}},
    )


def _ws_scope(query: str) -> dict[str, Any]:
    return {
        "type": "websocket",
        "path": "/events/ws",
        "query_string": query.encode("latin-1"),
        "headers": [],
        "state": {},
    }


def test_ws_requires_token_in_query() -> None:
    """浏览器 WS 不能带 Authorization 头，凭证只能走 ?token=；没有就拒绝握手。"""
    _, bundle = make_client()

    async def scenario() -> _WsSession:
        session = await _WsSession(bundle.websocket, _ws_scope("topics=domain.demo")).start()
        await session.wait_for(lambda: bool(session.closes()))
        await session.stop()
        return session

    session = asyncio.run(scenario())
    assert session.accepted() is False
    assert session.closes()[0]["code"] == 1008


def test_ws_pushes_events_after_publish() -> None:
    """真链路：HTTP 发布 → WS 收到；seq 从 1 递增，与 SSE 的 id 同一空间。"""
    client, bundle = make_client()
    token = login(client, scopes=["chat", "event:subscribe", "event:publish"])
    headers = {"authorization": f"Bearer {token}"}
    _publish_demo(client, headers, 0)
    _publish_demo(client, headers, 1)

    async def scenario() -> list[dict[str, Any]]:
        session = await _WsSession(
            bundle.websocket, _ws_scope(f"topics=domain.demo&token={token}")
        ).start()
        try:
            await session.wait_for(
                lambda: len([f for f in session.frames() if f["type"] == "event"]) >= 2
            )
        finally:
            await session.stop()
        return session.frames()

    frames = asyncio.run(scenario())
    assert frames[0]["type"] == "hello"
    assert frames[0]["replay"] == "offset"  # demo 有 store，能补课
    events = [f for f in frames if f["type"] == "event"]
    assert [f["seq"] for f in events] == [1, 2]
    assert [f["payload"]["i"] for f in events] == [0, 1]


def test_ws_resume_from_first_frame_does_not_repeat() -> None:
    """断开重连：首帧带 resume_from，不重复已收到的那条。"""
    client, bundle = make_client()
    token = login(client, scopes=["chat", "event:subscribe", "event:publish"])
    headers = {"authorization": f"Bearer {token}"}
    for index in range(3):
        _publish_demo(client, headers, index)

    async def scenario() -> list[dict[str, Any]]:
        session = await _WsSession(
            bundle.websocket, _ws_scope(f"token={token}")
        ).start()
        try:
            await session.push(json.dumps({"topics": "domain.demo", "resume_from": 2}))
            await session.wait_for(
                lambda: any(f["type"] == "event" for f in session.frames())
            )
        finally:
            await session.stop()
        return session.frames()

    frames = asyncio.run(scenario())
    assert frames[0]["type"] == "hello"
    assert frames[0]["cursor"] == 2
    assert [f["seq"] for f in frames if f["type"] == "event"] == [3]


# ---------------------------------------------------------------- 记忆自动抽取（Q-18.1）
def _extract(client: Any, headers: dict[str, str], body: dict[str, Any]) -> dict[str, Any]:
    status, _, payload = client.request("POST", "/memory/extract", headers=headers, body=body)
    assert status == 200, payload
    return payload


def test_memory_extract_is_idempotent_for_the_same_fact() -> None:
    """同一句话抽两次：只有一条记忆，版本号不动（幂等）。"""
    client, _ = make_client()
    headers = {"authorization": f"Bearer {login(client, sub='alice')}"}
    body = {
        "turns": ["我在上海", "我平时用 UTC+8"],
        "facts": [{"key": "user.timezone", "value": "Asia/Shanghai", "confidence": 0.9}],
    }

    first = _extract(client, headers, body)
    second = _extract(client, headers, body)

    assert first["ok"] is True and len(first["written"]) == 1
    assert [item["key"] for item in second["items"]] == ["fact:user.timezone"]
    assert second["items"][0]["version"] == 1
    assert second["skipped"] == 1
    assert second["stats"]["merged"] == 1


def test_memory_extract_supersedes_but_keeps_history() -> None:
    """改口：新值覆盖，旧值进 superseded 链（不物理删）。"""
    client, _ = make_client()
    headers = {"authorization": f"Bearer {login(client, sub='alice')}"}
    _extract(
        client,
        headers,
        {"turns": ["用 UTC"], "facts": [{"key": "user.timezone", "value": "UTC"}]},
    )

    payload = _extract(
        client,
        headers,
        {"turns": ["改用上海"], "facts": [{"key": "user.timezone", "value": "Asia/Shanghai"}]},
    )

    item = payload["items"][0]
    assert item["value"] == "Asia/Shanghai"
    assert item["version"] == 2
    assert len(item["superseded"]) == 1
    assert item["superseded"][0]["value"] == "UTC"
    assert payload["superseded"] == 1


def test_memory_extract_failure_does_not_break_the_call() -> None:
    """模型挂了：接口照样 200，dropped 增长，没有任何记忆被写坏。"""
    client, _ = make_client()
    headers = {"authorization": f"Bearer {login(client, sub='alice')}"}

    payload = _extract(
        client,
        headers,
        {"turns": ["随便说点什么"], "facts": [{"key": "k", "value": "v"}], "fail": True},
    )

    assert payload["ok"] is False
    assert payload["dropped"] == 1
    assert payload["items"] == []
    assert "ModelTimeoutError" in payload["stats"]["last_error"]

    # 打开状态里也能看到：故障只体现在计数上
    status, _, state = client.request("GET", "/memory/extract/state", headers=headers)
    assert status == 200
    assert state["stats"]["dropped"] == 1


def test_context_assemble_keeps_priority_under_tight_budget() -> None:
    """调小 budget：P0 一条不少，低优先级段被丢，总量不超限。"""
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request(
        "POST",
        "/context/assemble",
        headers=headers,
        body={"budget": 220, "turns": 12, "knowledge": 2, "tools": 3},
    )

    assert status == 200
    assert payload["tokens"] <= payload["available"]
    assert payload["over_budget"] is False
    # P0 永不进 dropped
    assert not any(name in {"system", "user"} for name in payload["dropped"])
    # 有东西被丢，且丢的是 P2/P3
    assert payload["dropped"]
    dropped_priorities = {
        trace["priority"] for trace in payload["traces"] if not trace["kept"]
    }
    assert dropped_priorities <= {"P2", "P3"}


def test_context_assemble_p0_overflow_returns_400() -> None:
    """P0 自己就超预算是配置问题：400 + context_overflow，不是 500。"""
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}

    # budget 有下限 50（P0 本身约 28 tok），所以用 reserve_output 把可用预算压到 5
    status, _, payload = client.request(
        "POST",
        "/context/assemble",
        headers=headers,
        body={"budget": 50, "reserve_output": 45},
    )

    assert status == 400
    assert payload["error"]["code"] == "context_overflow"
    assert "配置问题" in payload["error"]["message"]


def test_context_assemble_explain_names_dropped_layer() -> None:
    """台账是"那条记忆为什么没进上下文"的唯一答案来源。"""
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request(
        "POST",
        "/context/assemble",
        headers=headers,
        body={"budget": 240, "turns": 4, "knowledge": 3, "memories": 1, "tools": 0},
    )

    assert status == 200
    assert "knowledge:" in payload["explain"]
    assert any(trace["action"] == "dropped" for trace in payload["traces"])


def test_run_cancel_inside_node_stops_without_half_node() -> None:
    """节点内取消：停在该节点，state 里没有它的产出（不产生半个节点）。"""
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request(
        "POST", "/run/cancel-demo", headers=headers, body={"where": "inside"}
    )

    assert status == 200
    assert payload["status"] == "cancelled"
    assert payload["path"] == ["one", "two"]
    assert payload["state"] == {"step1": True}  # node_two 的 step2 没有落进来
    assert payload["cancel"]["reason"] == "演示：节点二里点的取消"
    assert payload["run_state"] == "cancelled"
    # 审计与事件都要留痕：补偿决策靠它
    assert len(payload["audit"]) == 1
    assert payload["audit"][0]["action"] == "run.cancel"
    assert payload["audit"][0]["resource"] == payload["run_id"]
    assert any(item["type"] == "cancel" for item in payload["events"])


def test_run_cancel_before_start_runs_nothing() -> None:
    """开跑前取消：第一个边界就停，图一步都不跑。"""
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request(
        "POST", "/run/cancel-demo", headers=headers, body={"where": "before"}
    )

    assert status == 200
    assert payload["status"] == "cancelled"
    assert payload["path"] == []
    assert payload["state"] == {}
    assert payload["run_state"] == "cancelled"


def test_run_cancel_demo_rejects_unknown_where() -> None:
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request(
        "POST", "/run/cancel-demo", headers=headers, body={"where": "later"}
    )

    assert status == 400
    assert payload["error"]["code"] == "bad_request"


def test_sandbox_matrix_reports_availability() -> None:
    """能力矩阵只说"能防什么"，可用性说"现在能不能用"——两者必须都在。"""
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request("GET", "/sandbox", headers=headers)

    assert status == 200
    names = {item["name"] for item in payload["sandboxes"]}
    assert {"inprocess", "subprocess"} <= names
    for item in payload["sandboxes"]:
        assert item["registered"] is True
        assert "available" in item
        if not item["available"]:
            assert item["unavailable_reason"]


def test_sandbox_matrix_probes_unregistered_candidates() -> None:
    """候选后端：探测但**不注册**——否则它会出现在"可用实现"里。"""
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request(
        "GET", "/sandbox?candidates=docker,microvm", headers=headers
    )

    assert status == 200
    by_name = {item["name"]: item for item in payload["sandboxes"]}
    for name in ("docker", "microvm"):
        assert name in by_name
        candidate = by_name[name]
        assert candidate["registered"] is False
        # 探测结果取决于运行机装没装 docker / microvm-runner，测试不能假设其中一种。
        # 唯一不变的是：探测必须给出明确结论——可用或带原因地不可用，且不抛错。
        assert isinstance(candidate["available"], bool)
        if not candidate["available"]:
            assert candidate["unavailable_reason"]
        assert candidate["isolation"] in {"container", "microvm"}

    # 内置两项仍在，且没被候选"顶掉"
    assert by_name["inprocess"]["available"] is True


def test_sandbox_matrix_rejects_unknown_candidate() -> None:
    client, _ = make_client()
    token = login(client)
    headers = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request(
        "GET", "/sandbox?candidates=firecracker", headers=headers
    )

    assert status == 200  # 探测不该因为名字写错就 500
    entry = next(item for item in payload["sandboxes"] if item["name"] == "firecracker")
    assert entry["available"] is False
    assert "未知的候选后端" in entry["unavailable_reason"]


# -------------------------------------------------------- 运行时模型配置（Q-28）
#
# 这组测试守的是「配置与执行不能是断的」这件事：以前 /model/*/probe 只做装配，
# /agent/run 永远跑脚本，用户配了模型也不生效，而且看不出来。


def test_model_config_is_process_local_and_never_echoes_the_key() -> None:
    """能下发、只回后四位、能清除；未配置时明确报 scripted 而不是假装。"""
    client, _ = make_client()
    token = login(client)
    auth = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request("GET", "/model/config", headers=auth)
    assert status == 200, payload
    assert payload["configured"] is False
    assert payload["provider"] == "scripted"

    # 空 key 必须当场拒绝，而不是存一条「看起来配好了」的配置
    status, _, payload = client.request(
        "POST",
        "/model/config",
        headers=auth,
        body={
            "kind": "openai-compat",
            "vendor": "deepseek",
            "model": "deepseek-chat",
            "base_url": "https://api.deepseek.com",
            "api_key": "",
        },
    )
    assert status == 400, payload

    secret = "sk-very-secret-abcd1234"
    status, _, payload = client.request(
        "POST",
        "/model/config",
        headers=auth,
        body={
            "kind": "openai-compat",
            "vendor": "deepseek",
            "model": "deepseek-chat",
            "base_url": "https://api.deepseek.com",
            "api_key": secret,
        },
    )
    assert status == 200, payload
    assert payload["configured"] is True
    assert payload["provider"] == "real:deepseek:deepseek-chat"
    assert payload["key_hint"] == "***1234"
    # 完整 key 不能出现在任何响应里 —— 包括下一次 GET
    assert secret not in json.dumps(payload)

    status, _, again = client.request("GET", "/model/config", headers=auth)
    assert status == 200
    assert again["configured"] is True
    assert again["key_hint"] == "***1234"
    assert secret not in json.dumps(again)

    status, _, payload = client.request("DELETE", "/model/config", headers=auth)
    assert status == 200, payload
    assert payload["cleared"] is True
    assert payload["provider"] == "scripted"
    status, _, payload = client.request("GET", "/model/config", headers=auth)
    assert payload["configured"] is False


def test_agent_run_uses_real_provider_and_reports_upstream_failure() -> None:
    """配了真模型就走真模型；不可达时如实报 502，绝不静默退回脚本假装成功。"""
    client, _ = make_client()
    token = login(client)
    auth = {"authorization": f"Bearer {token}"}

    # 127.0.0.1:9 必然拒绝：不依赖外网，也不会真的拖很久
    status, _, payload = client.request(
        "POST",
        "/model/config",
        headers=auth,
        body={
            "kind": "openai-compat",
            "vendor": "dead",
            "model": "m",
            "base_url": "http://127.0.0.1:9",
            "api_key": "sk-dead",
            "timeout": 0.5,
        },
    )
    assert status == 200, payload

    status, _, payload = client.request(
        "POST", "/agent/run", headers=auth, body={"text": "你好"}
    )
    assert status == 502, payload
    assert payload["provider"] == "real:dead:m"
    assert payload["error"]["code"] == "MODEL_UPSTREAM"
    assert "真模型调用失败" in payload["error"]["message"]


def test_agent_run_still_reports_scripted_when_unconfigured() -> None:
    """没配就还是脚本 provider，但必须在响应里写明 —— 让人知道这次验的是哪件事。"""
    client, _ = make_client()
    token = login(client)
    auth = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request(
        "POST", "/agent/run", headers=auth, body={"text": "你好"}
    )
    assert status == 200, payload
    assert payload["provider"] == "scripted"
    assert "假供应商" in payload["note"]


def test_engine_business_events_endpoint() -> None:
    """引擎执行期发业务事件：真跑图，并把三件「不报错但会踩」的事一次验掉。

    - 没有 sink 时 ``emit`` 返回 -1（而不是抛错）；
    - sink 自己抛异常只影响事件通道，业务照常跑完；
    - 执行结束后上下文复位（否则 sink 会泄给下一个请求）。
    """
    client, _ = make_client()
    token = login(client)
    auth = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request("POST", "/agent/engine-events", headers=auth, body={})

    assert status == 200, payload
    assert payload["status"] == "done"
    # 节点里发的两条业务事件，按发送顺序，payload 原样带出
    assert [item["type"] for item in payload["business_events"]] == ["tool_started", "llm_call"]
    assert payload["business_events"][0]["payload"]["tool"] == "search_docs"
    # sink 给的 offset 必须为正：说明事件真的交给了 sink，而不是被丢掉
    assert len(payload["offsets"]) == 2
    assert all(offset > 0 for offset in payload["offsets"])
    # 同一张图不给 on_event 再跑一轮：节点里同样的 emit 全部拿到 -1
    assert payload["without_sink_offsets"] == [-1, -1]
    # 引擎自己发的生命周期事件也走同一个 sink，业务事件不该混在里面
    assert "run_start" in payload["engine_events"]

    assert payload["no_sink_offset"] == -1
    assert payload["sink_failure"]["offset"] == -1
    assert payload["sink_failure"]["survived"] is True
    assert payload["after_run_sink_is_none"] is True
    # 宿主自己跑循环：手工 event_scope 里 emit 也能被收走
    assert payload["manual_scope_types"] == ["view"]


def test_engine_async_endpoint() -> None:
    """异步节点只有 AsyncEngine 会 await；同步引擎跑同一张图不报错但算错。"""
    client, _ = make_client()
    token = login(client)
    auth = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request("POST", "/agent/engine-async", headers=auth, body={})

    assert status == 200, payload
    assert payload["async"]["status"] == "done"
    assert payload["async"]["state"]["answer"] == "共 2 条"
    # 节点里那段 await 必须真的发生过：耗时里看得到
    assert payload["async"]["awaited_s"]
    assert payload["async"]["awaited_s"][0] >= 0.05

    # 同一张图、同一个 async 节点函数交给同步引擎：状态是 done，结果是错的
    assert payload["sync"]["status"] == "done"
    assert payload["sync"]["silently_wrong"] is True
    assert payload["sync"]["state"]["answer"] != payload["async"]["state"]["answer"]


def test_engine_runtime_endpoint() -> None:
    """runtime 是每次运行的外部依赖：进上下文、不进 state，缺省是 None。"""
    client, _ = make_client()
    token = login(client)
    auth = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request("POST", "/agent/engine-runtime", headers=auth, body={})

    assert status == 200, payload
    # 带 runtime：节点取到真依赖，并且真的用了它
    assert payload["with_runtime"]["state"]["db_present"] is True
    assert payload["with_runtime"]["db_queries"] == ["发票"]
    # 不带 runtime：同一个节点函数照样跑，缺省是 None
    assert payload["without_runtime"]["state"]["db_present"] is False
    assert payload["without_runtime"]["state"]["session_from_runtime"] is None
    # config 是构造期定型：两次运行取到的都一样（runtime 才是每次不同的那个）
    assert payload["with_runtime"]["state"]["config_key"] == "发票"
    assert payload["without_runtime"]["state"]["config_key"] == "发票"
    # 检查点里只有 state 的键——runtime 不在其中，恢复时要重新传
    assert payload["checkpoint"]["runtime_keys_present"] == []


def test_engine_checkpoint_endpoint() -> None:
    """异步检查点存储：node_checkpoints 决定写不写；同步 store 构造期就被拒。"""
    client, _ = make_client()
    token = login(client)
    auth = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request("POST", "/agent/engine-checkpoint", headers=auth, body={})

    assert status == 200, payload
    assert payload["store"]["versions"] == [1, 2]
    assert payload["store"]["latest_version"] == 2
    # 默认不写节点检查点：关着时历史为空
    assert payload["node_checkpoints_off"]["versions"] == []
    assert "必须是异步实现" in payload["sync_store_rejected"]


def test_tool_tiering_endpoint() -> None:
    """工具分层：真降级、真省体积、再传一遍不变形、激活后描述恢复。"""
    client, _ = make_client()
    token = login(client)
    auth = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request("POST", "/agent/tool-tiering", headers=auth, body={})

    assert status == 200, payload
    assert payload["resident_count"] == 2
    assert payload["deferred_count"] == 4
    # 延迟工具的 schema 退化为空壳，描述里带「需先查参数」标记
    deferred = {item["name"]: item for item in payload["tools"] if item["deferred"]}
    assert set(deferred) == set(payload["deferred_names"])
    assert all(not item["has_full_schema"] for item in deferred.values())
    assert all("需先查参数" in item["description"] for item in deferred.values())
    # 体积真的小了，而且再传一遍不变形
    assert payload["payload_chars"]["after"] < payload["payload_chars"]["before"]
    assert payload["idempotent"] is True
    # 激活的工具升级回完整 schema：描述里不该再挂着延迟标记
    assert "需先查参数" not in payload["activated_description"]


def test_tool_from_schema_endpoint() -> None:
    """手写 Schema 的工具：裸 dict 构造期报错、dict[str,Any] 看不到真字段、from_schema 完整。"""
    client, _ = make_client()
    token = login(client)
    auth = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request("POST", "/agent/tool-from-schema", headers=auth, body={})

    assert status == 200, payload
    # 第一种失败：构造期就报，不给「看起来能跑」的机会
    assert payload["from_function_bare_dict"]["raised"].startswith("UnsupportedTypeError")
    # 第二种失败：不报错，但模型只看到一个 params
    assert payload["from_function_typed_dict"]["visible_fields"] == ["params"]
    # from_schema：字段完整，且必填校验真的在跑
    assert payload["from_schema"]["visible_fields"] == ["overwrite", "path"]
    assert payload["invoke"]["ok"]["ok"] is True
    assert payload["invoke"]["bad_args"]["ok"] is False
    assert "path" in payload["invoke"]["bad_args"]["error"]
    # 元信息代理：装饰成工具后函数身份还在，未知属性仍然抛 AttributeError
    assert payload["proxied"]["callable"] is True
    assert payload["proxied"]["name"] == "handler"
    assert payload["proxied"]["has_unknown_attr"] is False


def test_tool_incremental_endpoint() -> None:
    """工具参数一凑齐就产出：第一个调用必须在流结束前到达调用方。"""
    client, _ = make_client()
    token = login(client)
    auth = {"authorization": f"Bearer {token}"}

    status, _, payload = client.request("POST", "/agent/tool-incremental", headers=auth, body={})

    assert status == 200, payload
    assert payload["events_total"] == 6
    calls = {item["name"]: item for item in payload["tool_calls"]}
    # 三片拼起来的参数必须是完整 dict，不是半截字符串
    assert calls["write_file"]["arguments"] == {"path": "a.py", "content": "print(1)"}
    assert calls["run_tests"]["arguments"] == {"suite": "unit"}
    # 关键的时点证据：工具调用片出现在 tail 之前——没等整个流写完就产出了
    assert payload["early"]["before_stream_end"] is True
    assert payload["early"]["first_call_chunk_index"] < payload["early"]["tail_chunk_index"]
    kinds = [item["kind"] for item in payload["timeline"]]
    # 文本可以先到（工具参数还在拼），但第一个 tool_calls 片必须在 tail 之前
    assert kinds[-1] == "tail"
    assert kinds.index("tool_calls") < kinds.index("tail")
    assert payload["text"] == "准备写文件"
