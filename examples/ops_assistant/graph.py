"""把编排、工具、审批串成一张图。

为什么直接用 ``Engine`` 而不是 ``App``：``App`` 封装了便利接口，但**没有暴露自定义节点
注册**（它内部固定注册了 agent/group/planner/supervisor/aggregate 五种）。本样板需要一个
「敏感动作前停下来等审批」的节点，所以直接用 Engine + NodeRegistry。

图：

    plan(planner) ──┬─→ inspect(多个分支，各查一个维度) ──┐
                    └──────────────────────────────────→ decide(aggregate) → gate(审批) → 结束

``plan`` 同时连 ``inspect`` 和 ``decide``：前者启动扇出，后者等所有分支回来再汇总。
``gate`` 是最后一个节点，它要么抛 ``NodeInterrupt`` 等批准，要么返回执行结果。
"""

from __future__ import annotations

import operator
from collections.abc import Mapping
from typing import Any

from apexpilot.agentkit.agent import Agent
from apexpilot.agentkit.checkpoint import MemoryCheckpointStore, MemoryInterruptStore
from apexpilot.agentkit.engine import (
    Engine,
    NodeInterrupt,
    NodeRegistry,
    RouterRegistry,
)
from apexpilot.kernel import EdgeSpec, GraphSpec, NodeDecl, NodeSpec
from apexpilot.modules.app import (
    AGENT_NODE_TYPE,
    AGGREGATE_NODE_TYPE,
    PLANNER_NODE_TYPE,
    AgentRegistry,
    make_agent_node,
    make_aggregate_node,
    make_planner_node,
)

from .models import PLANNER_PROMPT, SUMMARIZER_PROMPT, ModelSet
from .tools import run_dimension

APP_ID = "ops-assistant"
INSPECT_NODE_TYPE = "ops.inspect"
GATE_NODE_TYPE = "ops.gate"


# --------------------------------------------------------------------------- 节点


def make_inspect_node() -> Any:
    """一个排查维度：按子任务文本真去调工具。

    模型只决定「查哪几个维度」，真正查数据的是这里——所以接的即使是脚本模型，
    拿到的结论也是真实的。
    """

    def inspect(config: Mapping[str, Any], state: Mapping[str, Any]) -> Mapping[str, Any]:
        input_key = str(config.get("input_key", "input"))
        output_key = str(config.get("output_key", "results"))
        default_service = str(config.get("service", "api"))
        task = str(state.get(input_key) or "")
        service = str(state.get("service") or default_service)
        return {output_key: [run_dimension(task, service)]}

    return inspect


def make_gate_node() -> Any:
    """敏感动作的闸门：没批准就抛 NodeInterrupt，批准之后才产生副作用。

    两个纪律（``NodeInterrupt`` 的恢复语义要求）：
    1. **副作用必须放在 raise 之后**——节点恢复时会被从头重跑，raise 之前做的事会重复；
    2. 判断依据是 ``state["__approval__"]``，由 ``Engine.resume`` 自动注入。
    """

    def gate(config: Mapping[str, Any], state: Mapping[str, Any]) -> Mapping[str, Any]:
        approval = dict(state.get("__approval__") or {})
        service = str(config.get("service", "api"))
        final = str(state.get("final", ""))

        if approval.get("status") != "approved":
            raise NodeInterrupt(
                request=f"重启 {service} 服务",
                payload={
                    "service": service,
                    "why": "排查结论指向连接池耗尽，需要重启释放连接",
                    "conclusion": final,
                },
            )

        # ↓↓↓ 以下副作用只在批准后执行一次
        return {
            "acted": True,
            "action": f"已重启 {service}",
            "order_id": f"RESTART-{service}-0001",
            "approved_by": approval.get("by"),
            "approval_reason": approval.get("reason"),
        }

    return gate


# --------------------------------------------------------------------------- 图


def build_graph() -> GraphSpec:
    return GraphSpec(
        id=APP_ID,
        nodes=(
            NodeSpec(
                id="plan",
                type=PLANNER_NODE_TYPE,
                config={
                    "agent": "planner",
                    "target": "inspect",
                    "task_key": "input",  # 必须与 inspect 的 input_key 一致（第 09 章）
                    "max_tasks": 4,
                    "instructions": PLANNER_PROMPT,
                },
            ),
            NodeSpec(
                id="inspect",
                type=INSPECT_NODE_TYPE,
                config={"input_key": "input", "output_key": "results", "service": "api"},
            ),
            NodeSpec(
                id="decide",
                type=AGGREGATE_NODE_TYPE,
                config={
                    "agent": "summarizer",
                    "items_key": "results",
                    "output_key": "final",
                    "instructions": SUMMARIZER_PROMPT,
                },
            ),
            NodeSpec(
                id="gate",
                type=GATE_NODE_TYPE,
                config={"service": "api"},
            ),
        ),
        edges=(
            EdgeSpec(source="plan", target="inspect"),
            EdgeSpec(source="plan", target="decide"),
            EdgeSpec(source="inspect", target="decide"),
            EdgeSpec(source="decide", target="gate"),
        ),
        entry="plan",
    )


def build_engine(
    models: ModelSet, *, thread_id: str = "ops-1"
) -> tuple[Engine, MemoryCheckpointStore, MemoryInterruptStore]:
    """装配引擎。checkpoints 与 interrupts 必须成对提供，否则「能存不能恢复」。"""
    agents = AgentRegistry(APP_ID)
    agents.register(
        "planner", Agent(name="planner", instructions=PLANNER_PROMPT, model=models.planner)
    )
    agents.register(
        "summarizer",
        Agent(name="summarizer", instructions=SUMMARIZER_PROMPT, model=models.summarizer),
    )

    nodes = NodeRegistry(app_id=APP_ID)
    nodes.register(NodeDecl(type=AGENT_NODE_TYPE, versions=(1,)), make_agent_node(agents))
    nodes.register(NodeDecl(type=PLANNER_NODE_TYPE, versions=(1,)), make_planner_node(agents))
    nodes.register(NodeDecl(type=AGGREGATE_NODE_TYPE, versions=(1,)), make_aggregate_node(agents))
    nodes.register(NodeDecl(type=INSPECT_NODE_TYPE, versions=(1,)), make_inspect_node())
    nodes.register(NodeDecl(type=GATE_NODE_TYPE, versions=(1,)), make_gate_node())

    checkpoints = MemoryCheckpointStore()
    interrupts = MemoryInterruptStore()
    engine = Engine(
        build_graph(),
        nodes,
        RouterRegistry(),
        reducers={"results": operator.add},  # 三个分支各写一次，合并成列表
        checkpoints=checkpoints,
        interrupts=interrupts,
        thread_id=thread_id,
    )
    return engine, checkpoints, interrupts
