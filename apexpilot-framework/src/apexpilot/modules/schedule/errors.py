"""定时任务模块的错误。

复用内核的 ``ScheduleError`` 作为基类：使用者捕获调度相关错误时不该关心
「这是内核抛的还是模块抛的」。
"""

from __future__ import annotations

from apexpilot.kernel import ScheduleError

__all__ = ("UnknownHandlerError", "DuplicateHandlerError")


class UnknownHandlerError(ScheduleError):
    """``handler_ref`` 在注册表里找不到。

    恢复时遇到它的处理是**跳过该任务并记进报告**，而不是装一个空函数顶上——
    静默不干活的定时任务比明确失败的任务更难发现。
    """

    def __init__(self, handler_ref: str, known: tuple[str, ...] = ()) -> None:
        super().__init__(
            f"处理器 {handler_ref!r} 未注册（已注册：{list(known)}）"
            if known
            else f"处理器 {handler_ref!r} 未注册"
        )
        self.handler_ref = handler_ref


class DuplicateHandlerError(ScheduleError):
    """同名处理器被注册两次。后者会静默覆盖前者，必须挡掉。"""

    def __init__(self, name: str) -> None:
        super().__init__(f"处理器 {name!r} 已经注册过")
        self.name = name
