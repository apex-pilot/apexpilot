"""事件流：把一次图执行的过程变成可订阅、可续推、可对账的事件序列。

三个层次：

- :class:`ExecutionHandle` —— 后台执行体，独立于订阅者存在
- :class:`StreamSession` —— 订阅者，按 ``offset`` 游标消费，支持 ``Last-Event-ID`` 续推
- :class:`ExecutionStore` —— 事件存储，负责「事件 + 检查点」的原子提交

事件类型常量与 :class:`EventSink` 协议定义在 :mod:`apexpilot.agentkit.engine.events`
（生产侧契约），这里转出，方便消费者只 import 一个包。

规格见 ``docs/实施/P2-T17-stream规格.md``。
"""

from ..engine.events import (
    EVENT_TYPES,
    FANOUT,
    INTERRUPT,
    NODE_END,
    NODE_ERROR,
    NODE_START,
    RESUME,
    RUN_END,
    RUN_START,
    EventSink,
)
from .errors import ExecutionNotStartedError, InvalidLastEventIdError, StreamError
from .events import StreamEvent, to_stream_event
from .handle import ExecutionHandle, start
from .session import StreamSession, astream, parse_last_event_id
from .stores import ExecutionStore, MemoryExecutionStore

__all__ = (
    # 执行体与订阅
    "start",
    "ExecutionHandle",
    "StreamSession",
    "astream",
    "parse_last_event_id",
    # 事件
    "StreamEvent",
    "to_stream_event",
    "EventSink",
    "EVENT_TYPES",
    "RUN_START",
    "NODE_START",
    "NODE_END",
    "NODE_ERROR",
    "FANOUT",
    "INTERRUPT",
    "RESUME",
    "RUN_END",
    # 存储
    "ExecutionStore",
    "MemoryExecutionStore",
    # 错误
    "StreamError",
    "InvalidLastEventIdError",
    "ExecutionNotStartedError",
)
