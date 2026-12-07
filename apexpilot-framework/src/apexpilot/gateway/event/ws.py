"""事件订阅的 WebSocket 面（Q-16）。

与 SSE 是**同一套规则的另一条传输**，不是替代：

| 维度 | SSE | WS |
|---|---|---|
| 补课 / 实时 / 背压 / 租户过滤 | 同一份 ``EventGateway.astream_events`` | 同一份 |
| 续推游标 | ``Last-Event-ID`` 头 | **首帧** ``{"resume_from": N}`` 或 query ``resume_from=N`` |
| seq 空间 | ``id: N`` | 帧里的 ``seq`` —— **两个数字相等** |
| 「能不能补课」的告知 | 响应头 ``x-event-replay`` | 首帧 ``hello``（WS 没有响应头） |
| 背压 | ``domain`` 至少一次 / ``telemetry`` 最多一次 | 同一套，不另立 |

传输选择归宿主：同一个 ``EventGateway`` 可以同时挂 ``mount_events`` 与
``mount_events_ws``；**不做**「SSE 不通就自动降级到 WS」——那会让"重连语义"
随网络状况变化，而重连恰恰是最需要确定性的地方。

不做的仍是：对外 topic 通配订阅（``*`` 一律拒）、跨进程广播（那是 ``EventRelay``）。
"""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from typing import Any, Optional

from apexpilot.adapters.http import WebSocket, WebSocketDisconnected, WebSocketRouter
from apexpilot.kernel.event import Event

from .errors import EventGatewayError
from .gateway import EventGateway, parse_offset

__all__ = ("mount_events_ws",)

#: 关闭码：1008 = policy violation（RFC 6455 §7.4.1）。
#: 参数非法、未授权、首帧超时都用它——客户端要做的动作都一样：别重连，改请求。
CLOSE_POLICY_VIOLATION = 1008


def _hello_frame(gateway: EventGateway, topics: tuple[str, ...], cursor: int) -> dict[str, Any]:
    """首帧：WS 没有响应头，只能靠它告诉客户端「这条流能不能补课」。"""
    return {
        "type": "hello",
        "topics": list(topics),
        "cursor": cursor,
        # 与 SSE 的 x-event-replay 同一口径：没有 store 就是 none，别让客户端以为能续推
        "replay": "offset" if gateway.replay_available else "none",
    }


def _event_frame(event: Event) -> dict[str, Any]:
    """一帧一个事件。

    ``seq`` 就是 SSE 的 ``id``（同一个 offset 空间）。没有 store 时 offset 恒为 0，
    这里发 ``null`` 而不是 0——0 会让客户端当成"第 0 条之后还有"，白跑一次重连。
    """
    return {
        "type": "event",
        "seq": event.offset or None,
        "topic": event.type,
        "event_id": event.event_id,
        "timestamp": event.timestamp,
        "payload": dict(event.payload),
    }


def _error_frame(code: str, message: str) -> dict[str, Any]:
    return {"type": "error", "code": code, "message": message}


async def _read_control(socket: WebSocket) -> None:
    """读客户端帧：只认 ``ping``，其余忽略。

    这条连接是**纯推送流**，客户端不该发业务数据；但完全不读会让对端发来的帧堆在
    缓冲区里（某些服务器会因此判成"消费太慢"而断开）。读到断开就自然结束。
    """
    try:
        while True:
            text = await socket.receive_text()
            if text.strip().lower() == "ping":
                await socket.send_json({"type": "pong"})
    except WebSocketDisconnected:
        return
    except Exception:  # noqa: BLE001 - 控制通道的异常不该影响主推送流
        return


def mount_events_ws(
    router: WebSocketRouter,
    gateway: EventGateway,
    *,
    path: str = "/events/ws",
    require_scope: Optional[str] = None,
    handshake_timeout: float = 5.0,
) -> None:
    """挂载一条 WS 订阅端点。

    :param require_scope: 额外 scope；留空用网关自带的（默认 ``event:subscribe``）。
        显式传 ``""`` 表示不校验（只推荐在已由外层策略拦截的宿主里用）。
    :param handshake_timeout: 等首帧的秒数。query 里给了 topics 时不需要首帧。
    """
    scope_name = gateway.require_scope if require_scope is None else require_scope

    async def handle(socket: WebSocket) -> None:
        principal = socket.principal

        # 1) 鉴权在 accept 之前：未授权就不该建立连接（否则客户端会以为连上了）
        if scope_name and not (principal is not None and principal.has_scope(scope_name)):
            # 不抛异常：抛了会落到 WebSocketApp 的兜底关闭（1011 internal error），
            # 客户端会以为"服务端坏了"而重连——而它真正该做的是去要 scope。
            with suppress(WebSocketDisconnected):
                await socket.reject(CLOSE_POLICY_VIOLATION, f"缺少 scope {scope_name}")
            return

        tenant = None if principal is None else principal.tenant_id
        raw_topics = socket.query.get("topics")
        raw_resume = socket.query.get("resume_from") or socket.query.get("last_event_id")

        # 2) query 里给全了：**accept 之前**就能判定参数非法，直接拒握手
        if raw_topics:
            try:
                topics = gateway.validate_topics(raw_topics)
                cursor = parse_offset(raw_resume)
            except EventGatewayError as exc:
                with suppress(WebSocketDisconnected):
                    await socket.send_json(_error_frame("bad_request", str(exc)))
                    await socket.reject(CLOSE_POLICY_VIOLATION, "参数非法")
                return
        else:
            # 3) 走首帧：必须 accept 之后才能读，所以坏参数只能用 error 帧 + 1008 表达
            await socket.accept()
            try:
                raw = await asyncio.wait_for(socket.receive_text(), timeout=handshake_timeout)
                first = json.loads(raw)
            except asyncio.TimeoutError:
                await socket.send_json(
                    _error_frame("handshake_timeout", f"{handshake_timeout}s 内没有收到首帧")
                )
                await socket.close(CLOSE_POLICY_VIOLATION, "handshake timeout")
                return
            except (WebSocketDisconnected, json.JSONDecodeError) as exc:
                with suppress(WebSocketDisconnected):
                    await socket.send_json(_error_frame("bad_request", f"首帧无法解析：{exc}"))
                    await socket.close(CLOSE_POLICY_VIOLATION, "bad first frame")
                return
            if not isinstance(first, dict):
                await socket.send_json(_error_frame("bad_request", "首帧必须是 JSON 对象"))
                await socket.close(CLOSE_POLICY_VIOLATION, "bad first frame")
                return
            raw_topics = first.get("topics")
            raw_resume = first.get("resume_from", first.get("last_event_id", raw_resume))
            try:
                topics = gateway.validate_topics(
                    ",".join(raw_topics) if isinstance(raw_topics, list) else raw_topics
                )
                cursor = parse_offset(raw_resume)
            except EventGatewayError as exc:
                await socket.send_json(_error_frame("bad_request", str(exc)))
                await socket.close(CLOSE_POLICY_VIOLATION, "参数非法")
                return

        if socket.accepted is False:  # query 分支还没 accept
            await socket.accept()

        await socket.send_json(_hello_frame(gateway, topics, cursor))

        control = asyncio.create_task(_read_control(socket))
        try:
            async for event in gateway.astream_events(
                topics=topics, cursor=cursor, tenant=tenant
            ):
                await socket.send_json(_event_frame(event))
        except WebSocketDisconnected:
            # 对端断开是**正常路径**（"至少一次"靠客户端带 resume_from 回来续推）
            return
        finally:
            control.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await control

    router.get(path, handle)
