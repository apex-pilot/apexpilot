"""``modules/app`` 图编排底座的验证。

用假模型跑真实的 engine——这能同时验证两件容易错的事：agent 节点确实接进了
执行器（而不是在测试里被短路），以及 state 的读写字段没有串。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest

from apexpilot.agentkit.agent import Agent
from apexpilot.agentkit.engine import GraphNotRunnableError
from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import BaseModelProvider, ModelCapabilities, ModelChunk
from apexpilot.kernel import EdgeSpec, GraphSpec, NodeSpec
from apexpilot.modules.app import (
    AGENT_NODE_TYPE,
    AgentNodeConfig,
    AgentRegistry,
    App,
    AppAgent,
    AppError,
    DuplicateAgentError,
    InvalidNodeConfigError,
    UnknownAgentError,
)


class EchoModel(BaseModelProvider):
    """回固定文本，并记录收到的消息，便于断言 state 真的传到了模型。"""

    def __init__(self, text: str = "回答") -> None:
        self.text = text
        self.calls: list[tuple[Message, ...]] = []

    @property
    def model_id(self) -> str:
        return "fake:echo"

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities()

    async def _astream(
        self, messages: Sequence[Any], *, tools: Sequence[Any] = (), **options: Any
    ) -> AsyncIterator[ModelChunk]:
        self.calls.append(tuple(messages))
        yield ModelChunk(delta_text=self.text, finish_reason="stop")


def agent(name: str, text: str = "回答") -> Agent:
    return Agent(name=name, instructions=f"你是 {name}", model=EchoModel(text))


def node(node_id: str, agent_name: str, *, input_key: str = "in", output_key: str = "out"):
    return NodeSpec(
        id=node_id,
        type=AGENT_NODE_TYPE,
        config={"agent": agent_name, "input_key": input_key, "output_key": output_key},
    )


def linear(*nodes: NodeSpec, graph_id: str = "g") -> GraphSpec:
    edges = tuple(
        EdgeSpec(source=nodes[i].id, target=nodes[i + 1].id) for i in range(len(nodes) - 1)
    )
    return GraphSpec(id=graph_id, nodes=nodes, edges=edges, entry=nodes[0].id)


# ---------------------------------------------------------------- 注册表
def test_registry_registers_and_resolves() -> None:
    registry = AgentRegistry("demo")
    registry.register("writer", agent("writer"))

    assert "writer" in registry
    assert len(registry) == 1
    assert registry.names() == ("writer",)
    assert registry.resolve("writer").name == "writer"


def test_registry_rejects_duplicate() -> None:
    """后注册的不能静默覆盖先注册的——否则「谁生效」不可推断。"""
    registry = AgentRegistry()
    registry.register("writer", agent("writer"))

    with pytest.raises(DuplicateAgentError):
        registry.register("writer", agent("writer"))


def test_registry_unknown_lists_known() -> None:
    registry = AgentRegistry()
    registry.register("writer", agent("writer"))

    with pytest.raises(UnknownAgentError) as info:
        registry.resolve("missing")

    assert "writer" in str(info.value)


def test_registry_rejects_blank_name() -> None:
    with pytest.raises(ValueError, match="非空"):
        AgentRegistry().register("   ", agent("x"))


# ---------------------------------------------------------------- 配置
def test_node_config_requires_agent_field() -> None:
    with pytest.raises(InvalidNodeConfigError, match="agent"):
        AgentNodeConfig.from_mapping({"input_key": "in"})


def test_node_config_defaults_keys() -> None:
    config = AgentNodeConfig.from_mapping({"agent": "writer"})

    assert config.input_key == "input"
    assert config.output_key == "output"


def test_node_config_rejects_non_mapping() -> None:
    with pytest.raises(InvalidNodeConfigError, match="映射"):
        AgentNodeConfig.from_mapping(["not", "a", "dict"])


# ---------------------------------------------------------------- 执行
def test_single_agent_node_writes_output() -> None:
    app = App(
        name="demo",
        graph=linear(node("write", "writer")),
        agents=[AppAgent(name="writer", agent=agent("writer", "一段文字"))],
    )

    result = app.run({"in": "写点东西"})

    assert result.status == "done"
    assert result.state["out"] == "一段文字"


def test_state_input_reaches_the_model() -> None:
    """验证输入不是靠默认值蒙对的——模型确实收到了那句话。"""
    model = EchoModel("好")
    writer = Agent(name="writer", instructions="你是 writer", model=model)
    app = App(
        name="demo",
        graph=linear(node("write", "writer")),
        agents=[AppAgent(name="writer", agent=writer)],
    )

    app.run({"in": "今天天气怎么样"})

    sent = model.calls[0]
    assert any("今天天气怎么样" in getattr(message, "text", "") for message in sent)


def test_two_agents_chain_through_state() -> None:
    first = agent("a", "A 的结果")
    second = agent("b", "B 的结果")
    graph = linear(
        node("first", "a", input_key="in", output_key="mid"),
        node("second", "b", input_key="mid", output_key="out"),
    )
    app = App(
        name="demo",
        graph=graph,
        agents=[AppAgent(name="a", agent=first), AppAgent(name="b", agent=second)],
    )

    result = app.run({"in": "开始"})

    assert result.state["mid"] == "A 的结果"
    assert result.state["out"] == "B 的结果"


def test_input_accepts_message_list() -> None:
    app = App(
        name="demo",
        graph=linear(node("write", "writer")),
        agents=[AppAgent(name="writer", agent=agent("writer", "好"))],
    )

    result = app.run({"in": [Message.user("第一句"), "第二句"]})

    assert result.state["out"] == "好"


def test_missing_input_key_raises_app_error() -> None:
    app = App(
        name="demo",
        graph=linear(node("write", "writer")),
        agents=[AppAgent(name="writer", agent=agent("writer"))],
    )

    with pytest.raises(AppError, match="不存在"):
        app.run({})


def test_unsupported_input_type_raises_app_error() -> None:
    """不默默 ``str()``：模型收到 Python repr 会产出莫名其妙的结果。"""
    app = App(
        name="demo",
        graph=linear(node("write", "writer")),
        agents=[AppAgent(name="writer", agent=agent("writer"))],
    )

    with pytest.raises(AppError, match="类型不支持"):
        app.run({"in": {"not": "a message"}})


def test_unknown_agent_surfaces_at_run_time() -> None:
    app = App(
        name="demo",
        graph=linear(node("write", "ghost")),
        agents=[AppAgent(name="writer", agent=agent("writer"))],
    )

    with pytest.raises(UnknownAgentError):
        app.run({"in": "x"})


# ---------------------------------------------------------------- 路由
def test_router_decides_the_branch() -> None:
    def pick_short(state: Any, config: Any) -> bool:
        return len(str(state.get("in", ""))) < 5

    short = agent("short", "短的")
    long_ = agent("long", "长的")
    graph = GraphSpec(
        id="g",
        nodes=(
            node("start", "short", output_key="seed"),
            NodeSpec(
                id="short_path",
                type=AGENT_NODE_TYPE,
                config={"agent": "short", "input_key": "in", "output_key": "out"},
            ),
            NodeSpec(
                id="long_path",
                type=AGENT_NODE_TYPE,
                config={"agent": "long", "input_key": "in", "output_key": "out"},
            ),
        ),
        edges=(
            EdgeSpec(source="start", target="short_path", router="pick_short"),
            EdgeSpec(source="start", target="long_path", router="pick_long"),
        ),
        entry="start",
    )
    app = App(
        name="demo",
        graph=graph,
        agents=[
            AppAgent(name="short", agent=short),
            AppAgent(name="long", agent=long_),
        ],
        routers={"pick_short": pick_short, "pick_long": lambda s, c: not pick_short(s, c)},
    )

    result = app.run({"in": "短"})

    assert result.state["out"] == "短的"


# ---------------------------------------------------------------- 异步
def test_arun_matches_run() -> None:
    def build() -> App:
        return App(
            name="demo",
            graph=linear(node("write", "writer")),
            agents=[AppAgent(name="writer", agent=agent("writer", "一致"))],
        )

    sync_result = build().run({"in": "x"})
    async_result = asyncio.run(build().arun({"in": "x"}))

    assert sync_result.state["out"] == async_result.state["out"] == "一致"


def test_run_inside_event_loop_gives_actionable_error() -> None:
    """engine 是同步执行器。在 loop 里调 run 必须给出「改用 arun」的提示，
    而不是一句 asyncio.run() cannot be called from a running event loop。"""
    app = App(
        name="demo",
        graph=linear(node("write", "writer")),
        agents=[AppAgent(name="writer", agent=agent("writer"))],
    )

    async def scenario() -> None:
        with pytest.raises(AppError, match="App.arun"):
            app.run({"in": "x"})

    asyncio.run(scenario())


# ---------------------------------------------------------------- 隔离与装配
def test_two_apps_with_same_agent_name_do_not_leak() -> None:
    """一进程多 app 的隔离：同名 agent 必须各用各的。"""
    app_a = App(
        name="a",
        graph=linear(node("write", "writer")),
        agents=[AppAgent(name="writer", agent=agent("writer", "来自 A"))],
    )
    app_b = App(
        name="b",
        graph=linear(node("write", "writer")),
        agents=[AppAgent(name="writer", agent=agent("writer", "来自 B"))],
    )

    assert app_a.run({"in": "x"}).state["out"] == "来自 A"
    assert app_b.run({"in": "x"}).state["out"] == "来自 B"


def test_unknown_node_type_is_rejected_at_construction() -> None:
    """Engine 构造即校验：图里写了未注册的节点类型，装配期就报错。"""
    graph = GraphSpec(
        id="g",
        nodes=(NodeSpec(id="x", type="not.registered"),),
        edges=(),
        entry="x",
    )

    with pytest.raises(GraphNotRunnableError):
        App(name="demo", graph=graph, agents=[])


def test_app_exposes_read_only_views() -> None:
    built = App(
        name="demo",
        graph=linear(node("write", "writer")),
        agents=[AppAgent(name="writer", agent=agent("writer"))],
    )

    assert built.name == "demo"
    assert built.graph.id == "g"
    assert built.agents.names() == ("writer",)
    assert "App(" in repr(built)


def test_app_rejects_blank_name() -> None:
    with pytest.raises(ValueError, match="非空"):
        App(name="  ", graph=linear(node("w", "writer")), agents=[])
