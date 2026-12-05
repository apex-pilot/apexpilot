"""处理器注册表。

持久化的任务只存处理器名字，所以必须有一张「名字 → 函数」的表。这张表由宿主
在启动时填好——模块不猜、不自动发现：自动发现会让「任务突然开始跑某个同名的
别的函数」，而这事在线上极难排查。
"""

from __future__ import annotations

from typing import Any, Callable

from .errors import DuplicateHandlerError, UnknownHandlerError

__all__ = ("HandlerRegistry", "Handler")


Handler = Callable[[], Any]


class HandlerRegistry:
    """名字到无参函数的映射。"""

    def __init__(self) -> None:
        self._handlers: dict[str, Handler] = {}

    def register(self, name: str, fn: Handler) -> None:
        """登记一个处理器。同名重复登记抛错——后者静默覆盖前者是事故温床。"""
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"处理器名必须是非空字符串，当前为 {name!r}")
        if not callable(fn):
            raise TypeError(f"处理器必须是可调用对象，当前为 {type(fn).__name__}")
        key = name.strip()
        if key in self._handlers:
            raise DuplicateHandlerError(key)
        self._handlers[key] = fn

    def replace(self, name: str, fn: Handler) -> None:
        """显式替换。名字里有 replace 是为了让「覆盖」在调用处一眼可见。"""
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"处理器名必须是非空字符串，当前为 {name!r}")
        if not callable(fn):
            raise TypeError(f"处理器必须是可调用对象，当前为 {type(fn).__name__}")
        self._handlers[name.strip()] = fn

    def resolve(self, name: str) -> Handler:
        try:
            return self._handlers[name]
        except KeyError:
            raise UnknownHandlerError(name, self.names()) from None

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._handlers))

    def has(self, name: str) -> bool:
        return name in self._handlers

    def __len__(self) -> int:
        return len(self._handlers)

    def __repr__(self) -> str:
        return f"HandlerRegistry({self.names()!r})"
