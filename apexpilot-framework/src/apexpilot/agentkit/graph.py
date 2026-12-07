"""图构建器：用代码描述一张图，产出 ``kernel.graph.GraphSpec``。

为什么要有它，而不是让调用方直接拼 ``GraphSpec(nodes=(...), edges=(...))``：

- **边与节点分开声明**，最常见的错误是「边指向一个没声明的节点」。拼 dataclass
  时这个错误要等校验器跑完才暴露，且报错里只有 id；用构建器可以在 ``edge()``
  当场指出是谁写的这一行；
- **入口是显式的**。``GraphSpec.entry`` 是必填字符串，漏了只能靠报错反查；
  构建器用 ``entry=True`` 标节点，漏标时回退到第一个节点并在文档里写清楚；
- **校验只有一个入口**。结构校验（自环、不可达、版本）复用 ``kernel.graph`` 的
  ``GraphValidator``——不重写一份，否则两份校验迟早给出两种结论。

执行器（``agentkit.engine``）仍然自己跑图：这里只负责「把图描述对」，
不负责「把图跑起来」。合并两者会让「描述」与「执行」的失败原因混在一起。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..kernel.errors import ApexPilotError
from ..kernel.graph import EdgeSpec, GraphSpec, GraphValidator, NodeSpec

__all__ = ("Graph", "GraphError", "chain")


class GraphError(ApexPilotError):
    """图描述有误。与 ``GraphValidationError`` 的区别：这里是**构建期**错误
    （写错 id、漏了入口），那边是**结构**错误（不可达、自环）。"""


class Graph:
    """链式构建器。所有方法返回 ``self``，便于一段代码描述一张图。"""

    __slots__ = ("_edges", "_entry", "_id", "_nodes", "_schema_version")

    def __init__(self, graph_id: str, *, schema_version: int | None = None) -> None:
        if not isinstance(graph_id, str) or not graph_id.strip():
            raise GraphError("graph_id 必须是非空字符串")
        self._id = graph_id.strip()
        self._nodes: list[NodeSpec] = []
        self._edges: list[EdgeSpec] = []
        self._entry: str | None = None
        self._schema_version = schema_version

    # ------------------------------------------------------------------ 结构
    def node(
        self,
        node_id: str,
        *,
        type: str = "task",  # noqa: A002 - 与 NodeSpec 的字段同名，保持一致的读法
        version: int = 1,
        config: Mapping[str, Any] | None = None,
        entry: bool = False,
    ) -> Graph:
        """声明一个节点。``entry=True`` 标记入口。"""
        if any(existing.id == node_id for existing in self._nodes):
            raise GraphError(f"节点 {node_id!r} 重复声明")
        self._nodes.append(
            NodeSpec(id=node_id, type=type, version=version, config=dict(config or {}))
        )
        if entry:
            if self._entry is not None:
                # 多入口是「并行起点」，本构建器不支持——与其猜，不如要求显式建两条边
                raise GraphError(f"已经有入口 {self._entry!r}，不能再把 {node_id!r} 也标为入口")
            self._entry = node_id
        return self

    def edge(self, source: str, target: str, *, router: str | None = None) -> Graph:
        """声明一条边。端点不存在时**当场**报错。"""
        known = {node.id for node in self._nodes}
        for name in (source, target):
            if name not in known:
                raise GraphError(
                    f"边 {source!r} -> {target!r} 指向未声明的节点 {name!r}"
                    f"（已声明：{sorted(known) or '无'}）"
                )
        self._edges.append(EdgeSpec(source=source, target=target, router=router))
        return self

    def chain(self, *node_ids: str) -> Graph:
        """按顺序连成一条链。相邻两个之间加一条无条件边。"""
        for node_id in node_ids:
            if node_id not in {node.id for node in self._nodes}:
                raise GraphError(f"chain 里的 {node_id!r} 未声明")
        for left, right in zip(node_ids, node_ids[1:]):
            self.edge(left, right)
        return self

    # ------------------------------------------------------------------ 产出
    def build(self, *, validate: bool = True) -> GraphSpec:
        """产出 ``GraphSpec`` 并（默认）做结构校验。

        没显式标入口时用第一个节点：报错信息里会说明这个回退，
        免得「谁都能当入口」这种假设悄悄成立。
        """
        if not self._nodes:
            raise GraphError("空图：至少需要一个节点")
        entry = self._entry or self._nodes[0].id
        spec = GraphSpec(
            id=self._id,
            nodes=tuple(self._nodes),
            edges=tuple(self._edges),
            entry=entry,
            **({"schema_version": self._schema_version} if self._schema_version else {}),
        )
        if validate:
            GraphValidator().validate(spec)
        return spec

    def to_dict(self) -> dict[str, Any]:
        """``build()`` 的可序列化形态。给配置落库与跨进程传递用。"""
        spec = self.build()
        return {
            "id": spec.id,
            "entry": spec.entry,
            "schema_version": spec.schema_version,
            "nodes": [
                {
                    "id": node.id,
                    "type": node.type,
                    "version": node.version,
                    "config": dict(node.config),
                }
                for node in spec.nodes
            ],
            "edges": [
                {"source": edge.source, "target": edge.target, "router": edge.router}
                for edge in spec.edges
            ],
        }

    @property
    def node_ids(self) -> tuple[str, ...]:
        return tuple(node.id for node in self._nodes)

    def __repr__(self) -> str:
        return f"Graph(id={self._id!r}, nodes={len(self._nodes)}, edges={len(self._edges)})"


def chain(*node_ids: str) -> Graph:
    """``chain("a", "b")`` 的快捷方式：全是 ``task`` 节点的一条直线。"""
    graph = Graph("chain")
    for index, node_id in enumerate(node_ids):
        graph.node(node_id, entry=index == 0)
    graph.chain(*node_ids)
    return graph
