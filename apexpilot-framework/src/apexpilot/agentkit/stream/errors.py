"""事件流相关的错误。"""

from __future__ import annotations

__all__ = (
    "StreamError",
    "InvalidLastEventIdError",
    "ExecutionNotStartedError",
)


class StreamError(Exception):
    """事件流的基类错误。"""


class InvalidLastEventIdError(StreamError):
    """``last_event_id`` 不是合法的 offset。

    单独定义而不是直接抛 ``ValueError``：续推失败时会话通常已建立，调用方需要
    区分「我传错了参数」（可修正）与「存储坏了」（不可修正）。
    """

    def __init__(self, raw: object) -> None:
        super().__init__(
            f"last_event_id 必须是十进制非负整数字符串（事件 offset），当前为 {raw!r}"
        )
        self.raw = raw


class ExecutionNotStartedError(StreamError):
    """执行体还没开始跑就去取结果。"""
