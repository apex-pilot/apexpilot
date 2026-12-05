"""节点与路由的注册表。

两条不可破的规则：

1. **实现按 ``type`` 注册，不是按 ``node.id``**——同一个 type 会在多张图里以不同
   id 出现（子图里尤其明显），按 id 注册无法复用实现（spike-2 实测踩到）。
2. **注册即校验**：声明支持的版本与实现能处理的 config 类型必须自洽，问题在装
   配期暴露，不等到首次执行。
"""

from __future__ import annotations

import inspect
from typing import Any, Callable, Mapping, get_type_hints

from apexpilot.kernel.module import NodeDecl

from .config_schema import config_schema
from .errors import EngineError, UnknownNodeTypeError, UnknownRouterError

__all__ = ("NodeRegistry", "RouterRegistry", "NodeFn", "RouterFn")

#: 节点实现：(config + state 的合并映射) -> 状态增量 / 控制信号
NodeFn = Callable[[Mapping[str, Any]], Any]
#: 路由函数：(state, config) -> bool。签名固定，因此路由不需要版本化。
RouterFn = Callable[[Mapping[str, Any], Mapping[str, Any]], bool]

_JSON = dict[str, Any]


class NodeRegistry:
    """节点类型注册表：一个 type 一个实现，版本由 :class:`NodeDecl` 声明。"""

    __slots__ = ("_app_id", "_decls", "_impls", "_schemas")

    def __init__(self, app_id: str = "") -> None:
        self._app_id = app_id
        self._decls: dict[str, NodeDecl] = {}
        self._impls: dict[str, NodeFn] = {}
        self._schemas: dict[str, _JSON] = {}

    def __len__(self) -> int:
        return len(self._impls)

    @property
    def app_id(self) -> str:
        return self._app_id

    def register(self, decl: NodeDecl, fn: NodeFn) -> None:
        """注册一个节点实现。

        校验三件事：type 未被占用、fn 可调用、能从 fn 的第一个参数推导出 config
        类型（推导不出就给空 schema，表示「任意」——不阻断装配）。
        """
        if not isinstance(decl, NodeDecl):
            raise TypeError(f"decl 必须是 NodeDecl，当前为 {type(decl).__name__}")
        if decl.type in self._impls:
            raise EngineError(f"节点类型 {decl.type!r} 已被注册，不能重复注册")
        if not callable(fn):
            raise TypeError(f"节点 {decl.type!r} 的实现必须可调用，当前为 {type(fn).__name__}")

        self._decls[decl.type] = decl
        self._impls[decl.type] = fn
        self._schemas[decl.type] = config_schema(_first_param_type(fn))

    def decl(self, node_type: str) -> NodeDecl:
        try:
            return self._decls[node_type]
        except KeyError:
            raise UnknownNodeTypeError(node_type, node_type, self.types()) from None

    def resolve(self, node_type: str) -> NodeFn:
        try:
            return self._impls[node_type]
        except KeyError:
            raise UnknownNodeTypeError(node_type, node_type, self.types()) from None

    def supports(self, node_type: str, version: int) -> bool:
        return version in self.decl(node_type).versions

    def schema(self, node_type: str) -> _JSON:
        return self._schemas[node_type]

    def types(self) -> tuple[str, ...]:
        return tuple(sorted(self._impls))

    def clear(self) -> None:
        self._decls.clear()
        self._impls.clear()
        self._schemas.clear()

    def __repr__(self) -> str:
        return f"NodeRegistry(app_id={self._app_id!r}, types={self.types()})"


class RouterRegistry:
    """路由函数注册表：图里只能引用**注册过的名字**。

    这是把 ``EdgeSpec.condition`` 从「表达式字符串」改成「函数引用」的落点——
    能被执行的东西必须是宿主显式注册过的，杜绝注入。
    """

    __slots__ = ("_routers",)

    def __init__(self) -> None:
        self._routers: dict[str, RouterFn] = {}

    def __len__(self) -> int:
        return len(self._routers)

    def register(self, name: str, fn: RouterFn) -> None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"路由名必须是非空字符串，当前为 {name!r}")
        if name in self._routers:
            raise EngineError(f"路由 {name!r} 已被注册，不能重复注册")
        if not callable(fn):
            raise TypeError(f"路由 {name!r} 必须是可调用对象，当前为 {type(fn).__name__}")
        self._routers[name] = fn

    def resolve(self, name: str) -> RouterFn:
        try:
            return self._routers[name]
        except KeyError:
            raise UnknownRouterError(name, self.names()) from None

    def has(self, name: str) -> bool:
        return name in self._routers

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._routers))

    def clear(self) -> None:
        self._routers.clear()

    def __repr__(self) -> str:
        return f"RouterRegistry(routers={self.names()})"


def _first_param_type(fn: NodeFn) -> Any:
    """取节点实现的第一个参数类型注解——它就是 config 的类型。"""
    target = inspect.unwrap(fn)
    try:
        signature = inspect.signature(target)
    except (TypeError, ValueError):  # pragma: no cover - 内建函数等
        return inspect.Parameter.empty
    params = list(signature.parameters.values())
    if not params:
        return inspect.Parameter.empty
    try:
        hints = get_type_hints(target)
    except Exception:  # noqa: BLE001 - 注解无法解析时退化为「任意」
        hints = {}
    first = params[0]
    return hints.get(first.name, first.annotation)
