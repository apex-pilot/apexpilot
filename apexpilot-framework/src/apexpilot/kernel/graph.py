"""图结构与 schema 版本：只定义“图长什么样”，**不执行**。

与图执行器的分工：本模块只放稳定类型（节点、边、入口、版本）与结构校验；
调度、并发、中断等执行语义属于上层执行器，内核不依赖它们。

校验都在 :meth:`GraphValidator.validate` 里一次做完，失败即抛具体异常，
错误信息指明是哪条边 / 哪个节点——图是配置产物，报错要能直接对着配置改。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from .errors import (
    DuplicateNodeError,
    GraphSchemaTooNewError,
    GraphValidationError,
    UnreachableNodeError,
)

__all__ = ("NodeSpec", "EdgeSpec", "GraphSpec", "GraphValidator", "Router")

#: 路由函数签名——**固定，永不变化**。
#:
#: 固定签名意味着「函数名 + 签名」本身就是稳定契约，因此路由函数不需要版本化；
#: 需要演进的是节点 config（见 :class:`NodeSpec` 的 ``version``）。裁决见
#: ``docs/实施/裁决-Q09.md`` §5.2。
Router = Callable[[Mapping[str, Any], Mapping[str, Any]], bool]

#: 本内核能理解的最高 schema 版本。更高版本的图必须由更新内核处理，不做“尽力而为”解析。
SUPPORTED_SCHEMA_VERSION = 1

#: 边在错误信息里的写法。
_EDGE_ARROW = " → "


@dataclass(frozen=True)
class NodeSpec:
    """一个节点：类型由模块声明，``config`` 是该类型的配置。

    ``version`` 是 **config schema 的版本**，不是实现版本：整数、单调递增、
    永不复用。provider 在 manifest 的 ``nodes`` 里显式列出它支持哪些版本，
    装配期做精确成员检查——不做任何自动推导（裁决见 ``docs/实施/裁决-Q09.md``）。
    """

    id: str
    type: str
    version: int = 1
    config: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("id", "type"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} 必须是非空字符串，当前为 {value!r}")
        if not isinstance(self.config, Mapping):
            raise TypeError(f"config 必须是 Mapping，当前为 {type(self.config).__name__}")
        # 版本是 config schema 的版本，正整数才有意义；bool 是 int 的子类，要排除
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 1:
            raise ValueError(f"version 必须是正整数（config schema 版本），当前为 {self.version!r}")


@dataclass(frozen=True)
class EdgeSpec:
    """一条边。

    ``router`` 是**注册函数名**，不是表达式字符串：无条件边为 ``None``，条件边给出
    路由函数名，执行器在路由注册表里查（见 :class:`Router` 与 ``RouterRegistry``）。

    为什么不能是表达式字符串：图配置可能来自用户数据，用 ``eval`` 求值就是注入漏洞；
    改成「注册函数引用」后，能被执行的东西必须是宿主显式注册过的。
    """

    source: str
    target: str
    router: str | None = None

    def __post_init__(self) -> None:
        for name in ("source", "target"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} 必须是非空字符串，当前为 {value!r}")
        if self.router is not None and (
            not isinstance(self.router, str) or not self.router.strip()
        ):
            raise ValueError(f"router 必须是非空字符串或 None，当前为 {self.router!r}")

    @property
    def condition(self) -> str | None:
        """已废弃的旧名字，等价于 :attr:`router`（语义已从「表达式」改为「函数名」）。"""
        return self.router

    def __str__(self) -> str:
        """形如 ``a → b``，用于错误信息。"""
        return f"{self.source}{_EDGE_ARROW}{self.target}"


@dataclass(frozen=True)
class GraphSpec:
    """一张图的完整定义：节点、边、入口、schema 版本。"""

    id: str
    nodes: tuple[NodeSpec, ...]
    edges: tuple[EdgeSpec, ...]
    entry: str
    schema_version: int = SUPPORTED_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError(f"id 必须是非空字符串，当前为 {self.id!r}")
        object.__setattr__(self, "nodes", tuple(self.nodes))
        object.__setattr__(self, "edges", tuple(self.edges))


class GraphValidator:
    """结构校验器。无状态：校验只读传入的 spec，不缓存任何东西。"""

    __slots__ = ("_supported_schema_version",)

    def __init__(self, supported_schema_version: int = SUPPORTED_SCHEMA_VERSION) -> None:
        self._supported_schema_version = supported_schema_version

    @property
    def supported_schema_version(self) -> int:
        """本校验器能理解的最高 schema 版本。"""
        return self._supported_schema_version

    def validate(self, spec: GraphSpec) -> None:
        """校验图的封闭性：版本、节点唯一、入口存在、边端点存在、无自环、无不可达节点。

        校验顺序刻意从“最影响后续判断”的开始：版本不认识就不该继续解释结构；
        节点不唯一时，任何按 id 查找的结论都不可信。
        """
        if not isinstance(spec, GraphSpec):
            raise TypeError(f"spec 必须是 GraphSpec，当前为 {type(spec).__name__}")

        self._check_schema_version(spec)
        node_ids = self._check_unique_nodes(spec)
        self._check_entry(spec, node_ids)
        self._check_edges(spec, node_ids)
        self._check_reachable(spec, node_ids)

    # -------------------------------------------------------------------- 内部
    def _check_schema_version(self, spec: GraphSpec) -> None:
        if spec.schema_version > self._supported_schema_version:
            raise GraphSchemaTooNewError(
                f"图 {spec.id!r} 的 schema 版本为 {spec.schema_version}，"
                f"高于内核支持的 {self._supported_schema_version}"
            )

    @staticmethod
    def _check_unique_nodes(spec: GraphSpec) -> frozenset[str]:
        seen: dict[str, int] = {}
        for node in spec.nodes:
            seen[node.id] = seen.get(node.id, 0) + 1
        duplicated = tuple(sorted(node_id for node_id, count in seen.items() if count > 1))
        if duplicated:
            repeated = ", ".join(repr(node_id) for node_id in duplicated)
            raise DuplicateNodeError(f"图 {spec.id!r} 的节点 id 重复：{repeated}")
        return frozenset(seen)

    @staticmethod
    def _check_entry(spec: GraphSpec, node_ids: frozenset[str]) -> None:
        if spec.entry not in node_ids:
            raise GraphValidationError(
                f"图 {spec.id!r} 的入口节点 {spec.entry!r} 不在节点列表中"
                f"（现有节点：{', '.join(sorted(node_ids)) or '无'}）"
            )

    @staticmethod
    def _check_edges(spec: GraphSpec, node_ids: frozenset[str]) -> None:
        for edge in spec.edges:
            for end_name, end_value in (("source", edge.source), ("target", edge.target)):
                if end_value not in node_ids:
                    raise GraphValidationError(
                        f"图 {spec.id!r} 的边 {edge} 的 {end_name} 节点 {end_value!r} 不存在"
                    )
            if edge.source == edge.target:
                raise GraphValidationError(
                    f"图 {spec.id!r} 的边 {edge} 是自环（source 与 target 相同），会导致执行死循环"
                )

    @staticmethod
    def _check_reachable(spec: GraphSpec, node_ids: frozenset[str]) -> None:
        adjacency: dict[str, list[str]] = {node_id: [] for node_id in node_ids}
        for edge in spec.edges:
            adjacency[edge.source].append(edge.target)

        visited: set[str] = set()
        queue: list[str] = [spec.entry]
        while queue:
            current = queue.pop()
            if current in visited:
                continue
            visited.add(current)
            queue.extend(adjacency.get(current, ()))

        unreachable = tuple(sorted(node_ids - visited))
        if unreachable:
            raise UnreachableNodeError(
                f"图 {spec.id!r} 存在从入口 {spec.entry!r} 不可达的节点：{', '.join(unreachable)}"
            )
