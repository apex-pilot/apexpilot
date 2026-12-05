"""应用门面：一张图 + 一组 agent + 一个执行器。

``App`` 不新增执行机制——它就是 ``Engine`` 的装配层：把 agent 注册成节点类型，
把图和注册表交给 engine，于是检查点、断线续推、审批中断对应用自动生效。

**不提供 manifest / register(app)**：与 ``modules/schedule`` 不同，应用不是
「启动时被内加载的模块」，而是宿主代码直接构造的编排对象。没有服务定位器
（见 T20 的结论），注册进来也无处安放。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from typing import Any

from ...agentkit.engine import (
    Engine,
    NodeExecutionError,
    NodeRegistry,
    RouterFn,
    RouterRegistry,
    RunResult,
)
from ...kernel import GraphSpec, NodeDecl
from .errors import AppError
from .group import GROUP_NODE_TYPE, make_group_node
from .models import AppAgent
from .nodes import AGENT_NODE_TYPE, make_agent_node
from .planner import (
    AGGREGATE_NODE_TYPE,
    PLANNER_NODE_TYPE,
    make_aggregate_node,
    make_planner_node,
)
from .registry import AgentRegistry
from .supervisor import SUPERVISOR_NODE_TYPE, make_supervisor_node

__all__ = ("App",)


class App:
    """一个多 agent 应用。"""

    __slots__ = ("_agents", "_engine", "_graph", "_name", "_routers")

    def __init__(
        self,
        *,
        name: str,
        graph: GraphSpec,
        agents: Iterable[AppAgent],
        routers: Mapping[str, RouterFn] | None = None,
        checkpoints: Any = None,
        interrupts: Any = None,
        thread_id: str = "default",
        max_steps: int = 100,
        loop_window: int = 3,
        subgraphs: Mapping[str, GraphSpec] | None = None,
        reducers: Mapping[str, Any] | None = None,
        node_checkpoints: bool = False,
    ) -> None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"name 必须是非空字符串，当前为 {name!r}")
        self._name = name.strip()
        self._graph = graph

        self._agents = AgentRegistry(self._name)
        for item in agents:
            self._agents.register(item.name, item.agent)

        self._routers = RouterRegistry()
        for router_name, fn in (routers or {}).items():
            self._routers.register(router_name, fn)

        # 注册节点类型**必须**在构造 Engine 之前：Engine 构造即校验节点类型是否已注册
        nodes = NodeRegistry(app_id=self._name)
        nodes.register(NodeDecl(type=AGENT_NODE_TYPE, versions=(1,)), make_agent_node(self._agents))
        nodes.register(
            NodeDecl(type=SUPERVISOR_NODE_TYPE, versions=(1,)),
            make_supervisor_node(self._agents),
        )
        nodes.register(
            NodeDecl(type=PLANNER_NODE_TYPE, versions=(1,)), make_planner_node(self._agents)
        )
        nodes.register(
            NodeDecl(type=AGGREGATE_NODE_TYPE, versions=(1,)), make_aggregate_node(self._agents)
        )
        nodes.register(
            NodeDecl(type=GROUP_NODE_TYPE, versions=(1,)), make_group_node(self._agents)
        )

        self._engine = Engine(
            graph,
            nodes,
            self._routers,
            subgraphs=subgraphs,
            reducers=reducers,
            max_steps=max_steps,
            loop_window=loop_window,
            checkpoints=checkpoints,
            interrupts=interrupts,
            thread_id=thread_id,
            node_checkpoints=node_checkpoints,
        )

    # ------------------------------------------------------------------ 只读视图
    @property
    def name(self) -> str:
        return self._name

    @property
    def graph(self) -> GraphSpec:
        return self._graph

    @property
    def agents(self) -> AgentRegistry:
        return self._agents

    @property
    def engine(self) -> Engine:
        return self._engine

    # ------------------------------------------------------------------ 执行
    def run(
        self,
        state: Mapping[str, Any] | None = None,
        *,
        on_event: Any = None,
    ) -> RunResult:
        """同步执行。**不能在事件循环线程里调用**，那种场景用 :meth:`arun`。"""
        try:
            return self._engine.run(dict(state or {}), on_event=on_event)
        except NodeExecutionError as exc:
            raise _unwrap(exc) from None

    async def arun(
        self,
        state: Mapping[str, Any] | None = None,
        *,
        on_event: Any = None,
    ) -> RunResult:
        """异步执行：把整张图丢到工作线程。

        为什么不在异步层重写执行器：engine 的并发、检查点、中断恢复都是同步实现的，
        在它之上再加一层 async 只会多一处状态不一致。线程隔离的代价是每次节点
        内部起一个临时事件循环，相对一次 LLM 调用的量级可以忽略。
        """
        return await asyncio.to_thread(self.run, state, on_event=on_event)

    def resume(self, approval_id: str, *, on_event: Any = None) -> RunResult:
        """从审批中断处恢复。恢复语义完全由 engine 与 checkpoint 提供。"""
        try:
            return self._engine.resume(approval_id, on_event=on_event)
        except NodeExecutionError as exc:
            raise _unwrap(exc) from None

    def __repr__(self) -> str:
        return (
            f"App(name={self._name!r}, graph={self._graph.id!r}, "
            f"agents={list(self._agents.names())})"
        )


def _unwrap(exc: NodeExecutionError) -> BaseException:
    """把 engine 的包装异常还原成语义错误。

    engine 统一包成 ``NodeExecutionError`` 是为了给内核使用者提供稳定的
    「哪个节点、什么路径」定位。但对编排层使用者来说，真正有用的是原异常：
    想 ``except UnknownAgentError`` 的人，不该先手工拆 ``__cause__``。

    非 ``AppError`` 的原异常原样返回（由调用方重新抛出），避免吞掉别人的语义。
    """
    cause = exc.__cause__
    if isinstance(cause, AppError):
        if not cause.node_id:
            cause.node_id = getattr(exc, "node_id", "")
            cause.path = getattr(exc, "path", ())
        return cause
    return exc
