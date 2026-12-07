"""对话记忆：历史窗口、截断规则与摘要挂点。

与 ``kernel.memory`` 的分工：那边是**长期记忆存储**（跨会话、可检索、分域），
这里是**一次运行的对话历史**（有界、按窗口滚动、可以摘要压缩）。两者名字像，
但一个是持久化，一个是每次请求现算的上下文。

截断规则不是「取最后 N 条」，那条规则会造出**孤立的工具消息**：
第一条是 ``role=tool``，它对应的 assistant 工具调用已经被切掉了。多数模型 API
会直接报错（``tool_call_id`` 找不到调用），或者把工具结果误读成用户的新输入。
所以窗口必须往后再推，直到首条不是工具消息。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .message import Message, Role

__all__ = ("HistoryWindow", "trim_history")

Summarizer = Callable[[Sequence[Message]], str]


@dataclass(frozen=True)
class HistoryWindow:
    """历史窗口配置。

    :param max_messages: 最多保留几条。``None`` 或 ``<=0`` 表示不截断。
    :param summarizer: 截断前的摘要挂点。给了就返回「摘要消息 + 保留的尾部」，
        不给就是纯截断。摘要与截断共存，是因为「丢掉最早的十条」与
        「把最早的十条压成一句」在很多场景下效果差一个档次。
    """

    max_messages: int | None = None
    summarizer: Summarizer | None = field(default=None, compare=False)

    def trim(self, history: Sequence[Message]) -> tuple[Message, ...]:
        """按窗口截断，**绝不留下孤立的工具消息**。"""
        limit = self.max_messages
        if limit is None or limit <= 0 or len(history) <= limit:
            return tuple(history)

        dropped = list(history[: len(history) - limit])
        window = list(history[len(history) - limit :])
        while window and window[0].role is Role.TOOL:
            window.pop(0)

        if not window:
            # 窗口小到只剩工具结果：退化为最后一条非 tool 消息，
            # 至少让模型有话可接，而不是收到一串无主的结果。
            for message in reversed(history):
                if message.role is not Role.TOOL:
                    return (message,)
            return ()

        if self.summarizer is not None and dropped:
            summary = self.summarizer(tuple(dropped)).strip()
            if summary:
                # 摘要用 system 角色：它不是用户说的，混进 user 会让模型把它当成指令
                return (Message.system(summary, name="history_summary"), *window)
        return tuple(window)

    @property
    def bounded(self) -> bool:
        return self.max_messages is not None and self.max_messages > 0

    def stats(self, history: Sequence[Message]) -> dict[str, Any]:
        """窗口概况。给观测与试验台用：只报数量，不暴露内容。"""
        trimmed = self.trim(history)
        return {
            "input": len(history),
            "output": len(trimmed),
            "dropped": max(0, len(history) - len(trimmed)),
            "bounded": self.bounded,
            "summarized": self.summarizer is not None,
        }


def trim_history(history: Sequence[Message], limit: int | None) -> tuple[Message, ...]:
    """``HistoryWindow(max_messages=limit).trim(history)`` 的函数式写法。"""
    return HistoryWindow(max_messages=limit).trim(history)
