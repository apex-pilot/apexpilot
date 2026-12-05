"""G-MW 门禁：中间件三者同时在 + 流式不被缓冲 + 幂等只执行一次。

与 ``test_middleware.py`` 的分工：那边逐层守单元行为，这里只跑**真实装配**
（``ApexHttpApp`` + ``Router`` + 中间件链），因为门禁要回答的问题是「装出来的东西
对不对」，而不是「某一层的某个分支对不对」。

门禁判据（实施方案 §10）：

===========  ==========================================================
G-MW-a       流式首字节必须显著早于末字节（缓冲即挂）
G-MW-b       同键幂等只执行一次（串行 + 并发）
G-MW-c       三者在同一条链上同时生效，互不覆盖
===========  ==========================================================

一条必须写明的取舍：**重放不保证响应体逐字节相同**。缓存的是幂等层看到的原始业务
响应，重放时它照样要经过 UnifiedResponse，于是 body 里的 ``trace_id`` 是**本次**
请求的。要逐字节相同就得把 trace 也冻结成首次那次的，代价是重放请求在链路追踪里
消失——而「这个请求是谁发的、走了哪条链」比「和上次一模一样」更有用。本次是真重放
由 ``x-idempotent-replay: true`` 标记。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from apexpilot.adapters.http import (
    IdempotencyMiddleware,
    MiddlewareChain,
    Response,
    Router,
    TraceContextMiddleware,
    UnifiedResponseMiddleware,
    create_asgi_app,
)

TRACE = "0123456789abcdef0123456789abcdef"


class _Recorder:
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
        return {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in self.messages[0].get("headers", [])
        }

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


async def _call(
    app: Any,
    *,
    path: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> _Recorder:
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
    pending = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive() -> dict[str, Any]:
        if pending:
            return pending.pop(0)
        return {"type": "http.request", "body": b"", "more_body": False}

    recorder = _Recorder()
    await app(scope, receive, recorder)
    return recorder


def _build(counter: list[int]) -> Any:
    """真实装配：业务路由 + 三层中间件。"""
    router = Router()

    async def stream(request):
        async def generate():
            for index in range(3):
                yield f"data: {index}\n\n".encode()
                await asyncio.sleep(0.03)

        return Response.stream_response(
            generate(), headers={"content-type": "text/event-stream"}
        )

    async def order(request):
        counter.append(1)
        return Response.json({"serial": len(counter)}, status=201)

    router.add("GET", "/stream", stream)
    router.add("POST", "/orders", order)
    app = create_asgi_app(router=router)
    return MiddlewareChain(
        app,
        [
            TraceContextMiddleware(),
            IdempotencyMiddleware(),
            UnifiedResponseMiddleware(),
        ],
    )


async def test_gate_gmw_a_streaming_first_byte_precedes_last() -> None:
    """G-MW-a：三片必须分三次到达，且首末相隔 > 50ms。缓冲实现会立刻挂。"""
    app = _build([])
    recorder = await _call(app, path="/stream")

    assert recorder.chunks == [b"data: 0\n\n", b"data: 1\n\n", b"data: 2\n\n"]
    body_indexes = [
        i
        for i, message in enumerate(recorder.messages)
        if message.get("type") == "http.response.body" and message.get("body")
    ]
    elapsed = recorder.times[body_indexes[-1]] - recorder.times[body_indexes[0]]
    assert elapsed > 0.05, f"流式被缓冲：首末帧只隔 {elapsed * 1000:.1f}ms"


async def test_gate_gmw_b_idempotent_runs_once_serially() -> None:
    """G-MW-b（串行）：同键两次只产生一次业务调用。"""
    counter: list[int] = []
    app = _build(counter)
    headers = {"idempotency-key": "gate-serial", "authorization": "Bearer gate"}

    first = await _call(app, path="/orders", method="POST", headers=headers)
    second = await _call(app, path="/orders", method="POST", headers=headers)

    assert counter == [1]
    assert first.status == second.status == 201
    # 业务数据必须一致；trace_id 属于**当前**请求（见模块 docstring 的说明）
    assert json.loads(first.body)["data"] == json.loads(second.body)["data"] == {"serial": 1}
    assert second.headers.get("x-idempotent-replay") == "true"


async def test_gate_gmw_b_idempotent_runs_once_concurrently() -> None:
    """G-MW-b（并发）：同键并发只有一个请求真的执行。"""
    counter: list[int] = []
    app = _build(counter)
    headers = {"idempotency-key": "gate-race", "authorization": "Bearer gate"}

    first, second = await asyncio.gather(
        _call(app, path="/orders", method="POST", headers=headers),
        _call(app, path="/orders", method="POST", headers=headers),
    )

    assert counter == [1]
    assert json.loads(first.body)["data"] == json.loads(second.body)["data"] == {"serial": 1}
    marked = [r for r in (first, second) if r.headers.get("x-idempotent-replay") == "true"]
    assert len(marked) == 1


async def test_gate_gmw_c_three_layers_coexist() -> None:
    """G-MW-c：trace 回显、统一响应体、幂等重放三者同时成立。"""
    counter: list[int] = []
    app = _build(counter)
    headers = {
        "idempotency-key": "gate-all",
        "authorization": "Bearer gate",
        "x-trace-id": TRACE,
    }

    first = await _call(app, path="/orders", method="POST", headers=headers)
    second = await _call(app, path="/orders", method="POST", headers=headers)

    assert counter == [1]
    assert first.headers["x-trace-id"] == TRACE
    payload = json.loads(first.body)
    assert payload["code"] == 0
    assert payload["data"] == {"serial": 1}
    assert payload["trace_id"] == TRACE
    assert second.headers.get("x-idempotent-replay") == "true"


async def test_gate_gmw_c_streaming_still_wins_over_unified() -> None:
    """流式与统一响应同时装：流式必须优先（C-T2 的边界）。"""
    app = _build([])
    recorder = await _call(app, path="/stream")
    assert recorder.headers["content-type"].startswith("text/event-stream")
    assert recorder.chunks == [b"data: 0\n\n", b"data: 1\n\n", b"data: 2\n\n"]
    assert b'"code"' not in recorder.body
