"""单 agent 编进图：``agent_node`` 把一次 ReAct 循环包成引擎可编排的节点。

保护三件事：

1. 节点从 ``state[state_key]`` 读历史，把「原历史 + 最终 assistant 消息」写回同一键；
2. 完整结果走 ``on_result`` 回调，**不塞进 state**——图状态要能进检查点，必须可序列化；
3. ``register_agent_node`` 同时声明节点类型与版本，装配方不必自己记版本号。
"""

from __future__ import annotations

import pytest

from apexpilot.agentkit import (
    AGENT_NODE_TYPE,
    AGENT_NODE_VERSIONS,
    AgentGraph,
    AgentResult,
    FanOutGraph,
    Message,
    Usage,
    agent_node,
    interrupt,
    register_agent_node,
)
from apexpilot.agentkit.engine import AsyncEngine, NodeRegistry, RouterRegistry
from apexpilot.kernel import GraphSpec, NodeDecl, NodeSpec


class _StubAgent:
    """只实现 ``agent_node`` 需要的 ``name`` 与 ``run``，不碰网络。"""

    name = "stub"

    def __init__(self) -> None:
        self.seen: list[tuple[Message, ...]] = []

    async def run(self, messages):
        self.seen.append(tuple(messages))
        return AgentResult(
            message=Message.assistant("done"),
            steps=1,
            usage=Usage(),
        )


def _spec(node_type: str) -> GraphSpec:
    return GraphSpec(
        id="g",
        nodes=(NodeSpec(id="n", type=node_type),),
        edges=(),
        entry="n",
    )


@pytest.mark.asyncio
async def test_agent_node_appends_final_message_and_keeps_result_out_of_state():
    stub = _StubAgent()
    captured: list[AgentResult] = []
    node = agent_node(stub, on_result=captured.append)

    registry = NodeRegistry(app_id="test.agent_graph")
    registry.register(
        NodeDecl(type=AGENT_NODE_TYPE, versions=AGENT_NODE_VERSIONS), node
    )
    engine = AsyncEngine(_spec(AGENT_NODE_TYPE), registry, RouterRegistry())

    history = [Message.user("hi")]
    result = await engine.arun({"messages": history})

    assert [m.text for m in result.state["messages"]] == ["hi", "done"]
    assert "agent_result" not in result.state
    assert len(captured) == 1 and captured[0].steps == 1
    assert stub.seen == [tuple(history)]


def test_register_agent_node_declares_type_and_version():
    registry = NodeRegistry(app_id="test.agent_graph.register")

    register_agent_node(registry, _StubAgent())

    decl = registry.decl(AGENT_NODE_TYPE)
    assert decl.versions == AGENT_NODE_VERSIONS


@pytest.mark.asyncio
async def test_agent_graph_attaches_checkpoints_and_persists_state():
    """装上检查点存储后，agent 图在 ``thread_id`` 维度留下可恢复的快照。"""
    from apexpilot.agentkit.checkpoint.async_stores import (
        AsyncMemoryCheckpointStore,
        AsyncMemoryInterruptStore,
    )

    stub = _StubAgent()
    store = AsyncMemoryCheckpointStore()
    graph = AgentGraph(
        stub,
        state_key="messages",
        thread_id="thread-1",
        checkpoints=store,
        interrupts=AsyncMemoryInterruptStore(),
        node_checkpoints=True,
    )

    result = await graph.run([Message.user("hi")])

    assert result.status == "done"
    assert [m.text for m in result.state["messages"]] == ["hi", "done"]
    latest = await store.latest("thread-1")
    assert latest.version >= 1


@pytest.mark.asyncio
async def test_fan_out_graph_runs_branches_and_keeps_their_results_separate():
    """并发分支：每个 agent 用独立 state 键，互不覆盖，汇合后都在。"""
    left, right = _StubAgent(), _StubAgent()
    graph = FanOutGraph((left, right))

    result = await graph.run([Message.user("hi")])

    assert result.status == "done"
    per_branch = graph.branch_messages(result.state)
    assert [m.text for m in per_branch["agent_0"]] == ["hi", "done"]
    assert [m.text for m in per_branch["agent_1"]] == ["hi", "done"]
    assert len(left.seen) == 1 and len(right.seen) == 1


def test_interrupt_helper_builds_node_interrupt():
    from apexpilot.agentkit.engine.control import NodeInterrupt

    signal = interrupt("approval.needed", {"id": 1})
    assert isinstance(signal, NodeInterrupt)
    assert signal.request == "approval.needed"
    assert signal.payload == {"id": 1}
