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
