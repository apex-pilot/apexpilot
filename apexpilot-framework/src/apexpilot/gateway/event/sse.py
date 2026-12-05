"""事件订阅的 HTTP 端点（SSE）。

只做三件事：校验 scope → 校验 topic 白名单 → 把 ``EventGateway.stream()`` 包成
``Response.stream_response``。业务不认识 HTTP，HTTP 不认识分发。

**参数错误必须在发头之前发现**：SSE 的头一旦发出，状态码就再也改不了了；
等流开始才报「topic 不允许」，客户端只会看到一个 200 后面跟着空流。
"""

from __future__ import annotations

from typing import Optional

from apexpilot.adapters.http import Request, Response, Router
from apexpilot.gateway.auth.errors import InsufficientScopeError

from .errors import EventGatewayError
from .gateway import EventGateway, parse_offset

__all__ = ("mount_events",)


def mount_events(
    router: Router,
    gateway: EventGateway,
    *,
    path: str = "/events",
    require_scope: Optional[str] = None,
) -> None:
    """挂载 ``GET <path>`` 订阅端点。

    :param require_scope: 额外的 scope 名称；留空时用网关自带的（默认 ``event:subscribe``）。
        显式传 ``""`` 表示不校验（只推荐在已由外层策略拦截的宿主里用）。
    """
    scope_name = gateway.require_scope if require_scope is None else require_scope

    async def handle(request: Request) -> Response:
        principal = request.principal
        # 「匿名模式或公开路径上 principal 为 None」——不是匿名 Principal。
        # 直接调 has_scope 会 AttributeError → 500，所以先摊平。
        scopes = () if principal is None else tuple(sorted(principal.scopes))
        if scope_name and not (principal is not None and principal.has_scope(scope_name)):
            raise InsufficientScopeError(scope_name, scopes)

        try:
            topics = gateway.validate_topics(request.query.get("topics"))
            raw_last = (
                request.headers.get("last-event-id") or request.query.get("last_event_id")
            )
            cursor = parse_offset(raw_last)
        except EventGatewayError as exc:
            # 参数错误必须在**发头之前**处理：头一发出，状态码就再也改不了，
            # 客户端只会看到一个 200 后面跟着空流（看到 200 会当「成功但没数据」）
            return Response.error(400, "bad_request", str(exc))

        stream = gateway.stream(
            topics=topics,
            cursor=cursor,
            tenant=None if principal is None else principal.tenant_id,
        )
        return Response.stream_response(
            stream,
            headers={
                "content-type": "text/event-stream; charset=utf-8",
                "cache-control": "no-cache",
                "connection": "keep-alive",
                # 反代默认开 buffer，不关掉流会被攒起来再吐
                "x-accel-buffering": "no",
                # 让客户端知道这条流具不具备「至少一次」语义（无 store 时是 none）
                "x-event-replay": "offset" if gateway.replay_available else "none",
            },
        )

    router.get(path, handle)
