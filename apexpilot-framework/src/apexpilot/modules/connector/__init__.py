"""连接器模块：外部通道 ↔ 统一消息模型。

入站负责幂等（Webhook 重试是常态），出站负责凭证注入与熔断（对方挂了别再打）。
通道适配器由宿主实现，SDK 只提供协议与一个只用标准库的 ``EchoChannel``。
"""

from __future__ import annotations

from .channel import Channel, EchoChannel
from .circuit import CLOSED, HALF_OPEN, OPEN, CircuitBreaker
from .dedupe import DedupeStore, InMemoryDedupe
from .errors import (
    ConnectorError,
    DuplicateChannelError,
    InvalidMessageError,
    UnknownChannelError,
)
from .manifest import MANIFEST
from .models import (
    Attachment,
    DeliveryResult,
    InboundMessage,
    OutboundMessage,
    ReceiveResult,
)
from .service import ConnectorService

__all__ = (
    "CLOSED",
    "HALF_OPEN",
    "MANIFEST",
    "OPEN",
    "Attachment",
    "Channel",
    "CircuitBreaker",
    "ConnectorError",
    "ConnectorService",
    "DedupeStore",
    "DeliveryResult",
    "DuplicateChannelError",
    "EchoChannel",
    "InMemoryDedupe",
    "InboundMessage",
    "InvalidMessageError",
    "OutboundMessage",
    "ReceiveResult",
    "UnknownChannelError",
)
