"""取消令牌：父子级联的协作式取消。

## 与 ``agentkit.engine.runcontrol`` 的分工

``runcontrol`` 管**运行态**：``RunState`` 落库、``CancelRequest`` 跨进程传递、
``check_cancelled()`` 在当前作用域内判取消。它是「一次 run 被外面叫停」的通道。

本模块管**调用树内部**的取消传播：父执行取消时，它派生的子执行、正在跑的
LLM 请求、工具调用、子进程要一起停，且「停止原因」要能沿树往下带。这是纯对象
关系，不涉及持久化，也不需要跨进程——所以放在 kernel，只用标准库、可单测。

## 为什么不用 ``asyncio.CancelledError``

``asyncio`` 的取消是**任务级**的：``task.cancel()`` 只作用于那一个 Task，父子关系
要调用方自己维护；而且 ``CancelledError`` 在 ``except Exception`` 里抓不到，
业务代码很容易漏掉。这里用一个显式的 ``CancelledError(RuntimeError)``：
- 能被常规异常处理捕获并转成「已取消」的返回；
- 携带 ``reason``，日志与前端能显示真实原因（用户点了停止 / 父执行超时 / 服务关闭）。

两者可以叠加：``link_to_task`` 把令牌与 asyncio Task 联动，令牌取消时顺带
``task.cancel()``，让阻塞在 IO 上的协程及时退出。
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Optional

__all__ = (
    "CancellationToken",
    "CancellationTokenSource",
    "CancelledError",
    "cancel_on_task",
)


class CancelledError(RuntimeError):
    """执行被取消的专用异常（避免与 ``asyncio.CancelledError`` 混淆）。"""


class CancellationToken:
    """取消令牌（只读视图）。"""

    __slots__ = ("_source",)

    def __init__(self, source: "CancellationTokenSource") -> None:
        self._source = source

    @property
    def is_cancelled(self) -> bool:
        return self._source.is_cancelled

    @property
    def reason(self) -> Optional[str]:
        return self._source.reason

    def throw_if_cancelled(self) -> None:
        """若已取消则抛 :class:`CancelledError`。"""
        if self._source.is_cancelled:
            raise CancelledError(self._source.reason or "execution cancelled")

    def register(self, callback: Callable[[], Any]) -> None:
        """注册取消回调（已取消时**立即**执行，而不是永不被调用）。"""
        self._source.register(callback)


class CancellationTokenSource:
    """取消源：可级联到子源，也可单方面触发。"""

    __slots__ = ("_parent", "_cancelled", "_reason", "_children", "_callbacks")

    def __init__(self, parent: Optional["CancellationTokenSource"] = None) -> None:
        self._parent = parent
        self._cancelled = False
        self._reason: Optional[str] = None
        self._children: set["CancellationTokenSource"] = set()
        self._callbacks: list[Callable[[], Any]] = []
        if parent is not None:
            parent._children.add(self)
            # 父已取消：子立刻继承取消态，避免「新建的子执行在已取消的父下继续跑」
            if parent.is_cancelled:
                self._cancel(parent.reason or "parent cancelled")

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled

    @property
    def reason(self) -> Optional[str]:
        return self._reason

    @property
    def token(self) -> CancellationToken:
        """只读令牌视图（交给被取消方持有的那一个）。"""
        return CancellationToken(self)

    def request_cancel(self, reason: Optional[str] = None) -> None:
        """请求取消（幂等）：级联取消所有子源。"""
        self._cancel(reason or "cancelled by user")

    def register(self, callback: Callable[[], Any]) -> None:
        """注册取消回调；已取消时立即执行一次。"""
        if self._cancelled:
            try:
                callback()
            except Exception:  # noqa: BLE001, S110 - 已取消后注册的回调失败可忽略
                pass
            return
        self._callbacks.append(callback)

    def _cancel(self, reason: str) -> None:
        if self._cancelled:
            return
        self._cancelled = True
        self._reason = reason
        for cb in list(self._callbacks):
            try:
                cb()
            except Exception:  # noqa: BLE001, S110 - 回调失败不影响取消传播
                pass
        self._callbacks.clear()
        for child in list(self._children):
            child._cancel(f"{reason} (cascade)")
        self._children.clear()

    def link_to_task(self, task: "asyncio.Task[Any]") -> None:
        """与本源联动：取消时顺带 ``task.cancel()``（让阻塞 IO 及时退出）。"""
        self.register(lambda: task.cancel() if not task.done() else None)


def cancel_on_task(
    source: CancellationTokenSource, task: "asyncio.Task[Any]"
) -> None:
    """便捷：``source`` 取消时取消指定 asyncio Task。"""
    source.link_to_task(task)
