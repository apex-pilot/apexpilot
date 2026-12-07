"""事件网关：把 ``EventBus`` 上的事件变成可订阅的 ``text/event-stream``。

层次：

- ``kernel/event`` —— 总线（进程内发布订阅 + 可选 store + 死信）
- ``gateway/event``（本包）—— 对外出口：白名单、背压、SSE / WS 两种传输与同一条续推游标
- ``agentkit/stream`` —— 图执行过程的事件（它自己带 ``Last-Event-ID`` 语义，两者不混）

规格见 ``docs/实施/P3-事件网关规格.md``。
"""

from __future__ import annotations

from .errors import EventGatewayError, InvalidLastEventIdError, TopicNotAllowedError
from .fanout import EventFanout, Subscriber
from .gateway import EventGateway, parse_offset
from .models import (
    DeliveryPolicy,
    EventStats,
    SubscriberConfig,
    covers,
    default_policy_of,
    matches_topic,
)
from .relay import EventRelay
from .sse import mount_events
from .ws import mount_events_ws

__all__ = (
    "DeliveryPolicy",
    "EventFanout",
    "EventGateway",
    "EventGatewayError",
    "EventRelay",
    "EventStats",
    "InvalidLastEventIdError",
    "Subscriber",
    "SubscriberConfig",
    "TopicNotAllowedError",
    "covers",
    "default_policy_of",
    "matches_topic",
    "mount_events",
    "mount_events_ws",
    "parse_offset",
)
