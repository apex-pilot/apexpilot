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
            (k.lower().encode("latin-1"), v.encode("latin-1"))
            for k, v in (headers or {}).items()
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
