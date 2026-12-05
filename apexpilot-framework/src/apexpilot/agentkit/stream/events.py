"""事件对象。

:class:`StreamEvent` 是**消费者看到**的事件——比存储层的 ``kernel.Event`` 多一个
``offset``，因为断线续推只需要「某条之后」，而 offset 是这个语义的唯一载体
（``Event.event_id`` 是 UUID，不可比较）。
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping

from apexpilot.kernel.event import Event

__all__ = ("StreamEvent", "to_stream_event")


@dataclass(frozen=True)
class StreamEvent:
    """一条可直接下发给客户端的事件。"""

    offset: int
    type: str
    payload: Mapping[str, Any]
    timestamp: float = 0.0

    def __post_init__(self) -> None:
        if not isinstance(self.offset, int) or isinstance(self.offset, bool) or self.offset < 0:
            raise ValueError(f"offset 必须是 >= 0 的整数，当前为 {self.offset!r}")
        if not isinstance(self.payload, Mapping):
            raise TypeError(f"payload 必须是 Mapping，当前为 {type(self.payload).__name__}")
        # 同一个事件可能发给多个订阅者，可变 payload 会让先读的改掉后读的看到的内容。
        object.__setattr__(self, "payload", MappingProxyType(dict(self.payload)))

    @property
    def last_event_id(self) -> str:
        """把它当作 Last-Event-ID 回传给下一次 :meth:`subscribe`。"""
        return str(self.offset)


def to_stream_event(offset: int, event: Event) -> StreamEvent:
    """把存储层事件包装成对外事件。"""
    return StreamEvent(
        offset=offset,
        type=event.type,
        payload=event.payload,
        timestamp=event.timestamp,
    )
