"""路由：方法与路径匹配，路径参数从模板解析。

自己写而不是用框架的：路由规则很少（几十条），而引入框架会把「怎么组织路由」
变成 SDK 的约束，违反「适配层不该替宿主做决定」。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .types import Request

__all__ = ("Route", "Router")

Handler = Callable[[Request], Any]
"""处理器。可以是同步函数或协程函数（内部会 await）。"""

_PARAM = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    handler: Handler

    def __post_init__(self) -> None:
        if not isinstance(self.method, str) or not self.method.strip():
            raise ValueError(f"method 必须是非空字符串，当前为 {self.method!r}")
        object.__setattr__(self, "method", self.method.strip().upper())
        if not isinstance(self.path, str) or not self.path.startswith("/"):
            raise ValueError(f"path 必须以 / 开头，当前为 {self.path!r}")
        if not callable(self.handler):
            raise TypeError(f"handler 必须可调用，当前为 {type(self.handler).__name__}")

    @property
    def pattern(self) -> re.Pattern[str]:
        """把 ``/a/{id}`` 编译成正则。模型重编译可忽略（路由数量很小）。"""
        pieces = []
        cursor = 0
        for match in _PARAM.finditer(self.path):
            pieces.append(re.escape(self.path[cursor : match.start()]))
            pieces.append(f"(?P<{match.group(1)}>[^/]+)")
            cursor = match.end()
        pieces.append(re.escape(self.path[cursor:]))
        return re.compile("^" + "".join(pieces) + "$")


class Router:
    """路由表。注册即校验：重复路由在装配期报错，不拖到第一次请求。"""

    __slots__ = ("_routes",)

    def __init__(self) -> None:
        self._routes: list[Route] = []

    def add(self, method: str, path: str, handler: Handler) -> Route:
        route = Route(method=method, path=path, handler=handler)
        for existing in self._routes:
            if existing.method == route.method and existing.path == route.path:
                raise ValueError(
                    f"路由 {route.method} {route.path} 已注册，不能重复"
                )
        self._routes.append(route)
        return route

    def get(self, path: str, handler: Handler) -> Route:
        return self.add("GET", path, handler)

    def post(self, path: str, handler: Handler) -> Route:
        return self.add("POST", path, handler)

    def routes(self) -> tuple[Route, ...]:
        return tuple(self._routes)

    def match(
        self, method: str, path: str
    ) -> tuple[Route | None, Mapping[str, str], bool]:
        """返回 ``(命中的路由, 路径参数, 路径存在但方法不对)``。

        第三个返回值用于区分 404 与 405：路径有了但方法不匹配应该返回 405 并带
        ``Allow`` 头，而不是含糊地 404。
        """
        upper = method.upper()
        path_matched = False
        for route in self._routes:
            found = route.pattern.match(path)
            if not found:
                continue
            path_matched = True
            if route.method == upper:
                return route, found.groupdict(), False
        return None, {}, path_matched

    def allowed_methods(self, path: str) -> Sequence[str]:
        result: list[str] = []
        for route in self._routes:
            if route.pattern.match(path):
                result.append(route.method)
        return tuple(sorted(result))
