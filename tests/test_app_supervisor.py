"""``app.supervisor`` 节点的验证。

重点在两条硬约束上：模型输出必须对白名单校验（不猜），轮数上限必须自己管
（engine 的 loop_window 拦不住每一轮都改 state 的调度）。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest

from apexpilot.agentkit.agent import Agent
from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import BaseModelProvider, ModelCapabilities, ModelChunk
from apexpilot.kernel import EdgeSpec, GraphSpec, NodeSpec
from apexpilot.modules.app import (
    AGENT_NODE_TYPE,
    SUPERVISOR_NODE_TYPE,
    App,
    AppAgent,
    AppError,
    InvalidNodeConfigError,
    SupervisorNodeConfig,
)


class ScriptedModel(BaseModelProvider):
    """按脚本依次返回文本；脚本用完后返回 ``fallback``。"""

    def __init__(self, *texts: str, fallback: str = "DONE") -> None:
        self.texts = list(texts)
        self.fallback = fallback
        self.calls: list[tuple[Message, ...]] = []

    @property
    def model_id(self) -> str:
        return "fake:scripted"

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities()

    async def _astream(
        self, messages: Sequence[Any], *, tools: Sequence[Any] = (), **options: Any
    ) -> AsyncIterator[ModelChunk]:
        self.calls.append(tuple(messages))
        text = self.texts.pop(0) if self.texts else self.fallback
        yield ModelChunk(delta_text=text, finish_reason="stop")


def agent(name: str, model: BaseModelProvider) -> Agent:
    return Agent(name=name, instructions=f"你是 {name}", model=model)


def supervisor_config(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "agent": "boss",
        "candidates": ["work", "review"],
    }
    base.update(overrides)
    return base


def build_app(
    *,
    supervisor_texts: Sequence[str],
    work_text: str = "干完了",
    max_rounds: int = 5,
) -> tuple[App, ScriptedModel, ScriptedModel]:
    """sup ↔ work 的循环图，sup 决定何时结束。

    结束判定用路由而不是靠「出边为空」：一条出边都不给的节点在图校验里是可疑的，
    而且 DONE 时仍需要走向收尾节点。
    """
    boss_model = ScriptedModel(*supervisor_texts)
    work_model = ScriptedModel(work_text, fallback=work_text)

    graph = GraphSpec(
        id="g",
        nodes=(
            NodeSpec(
                id="sup",
                type=SUPERVISOR_NODE_TYPE,
                config=supervisor_config(max_rounds=max_rounds),
            ),
            NodeSpec(
                id="work",
                type=AGENT_NODE_TYPE,
                config={"agent": "worker", "input_key": "input", "output_key": "draft"},
            ),
            NodeSpec(
                id="end",
                type=AGENT_NODE_TYPE,
                config={"agent": "worker", "input_key": "input", "output_key": "final"},
            ),
        ),
        edges=(
            EdgeSpec(source="sup", target="work", router="not_done"),
            EdgeSpec(source="sup", target="end", router="is_done"),
            EdgeSpec(source="work", target="sup"),
        ),
        entry="sup",
    )
    app = App(
        name="demo",
        graph=graph,
        agents=[
            AppAgent(name="boss", agent=agent("boss", boss_model)),
            AppAgent(name="worker", agent=agent("worker", work_model)),
        ],
        routers={
            "is_done": lambda state, config: state.get("next") == "DONE",
            "not_done": lambda state, config: state.get("next") != "DONE",
        },
    )
    return app, boss_model, work_model


# ---------------------------------------------------------------- 配置
def test_config_requires_candidates() -> None:
    with pytest.raises(InvalidNodeConfigError, match="candidates"):
        SupervisorNodeConfig.from_mapping({"agent": "boss"})


def test_config_rejects_empty_candidates() -> None:
    with pytest.raises(InvalidNodeConfigError, match="不能为空"):
        SupervisorNodeConfig(agent="boss", candidates=())


def test_config_rejects_duplicate_candidates() -> None:
    with pytest.raises(InvalidNodeConfigError, match="重复"):
        SupervisorNodeConfig(agent="boss", candidates=("a", "a"))


def test_config_rejects_done_token_collision() -> None:
    """``DONE`` 与候选重名时，「结束」和「跳转」就分不清了。"""
    with pytest.raises(InvalidNodeConfigError, match="无法区分"):
        SupervisorNodeConfig(agent="boss", candidates=("a", "DONE"))


def test_config_rejects_zero_rounds() -> None:
    with pytest.raises(InvalidNodeConfigError, match="max_rounds"):
        SupervisorNodeConfig(agent="boss", candidates=("a",), max_rounds=0)


def test_config_defaults() -> None:
    config = SupervisorNodeConfig.from_mapping({"agent": "boss", "candidates": ["a"]})

    assert config.done_token == "DONE"
    assert config.output_key == "next"
    assert config.max_rounds == 10


# ---------------------------------------------------------------- 调度
def test_supervisor_jumps_to_chosen_node() -> None:
    app, boss_model, _ = build_app(supervisor_texts=["work", "DONE"])

    result = app.run({"input": "开始"})

    assert result.status == "done"
    # 第一轮调度结果必须留在 state 里——这是可恢复性的前提
    assert result.state["next"] == "DONE"
    assert result.state["__supervisor_rounds"] == 2
    assert result.state["draft"] == "干完了"
    assert len(boss_model.calls) == 2


def test_done_token_routes_out_through_edges() -> None:
    app, _, _ = build_app(supervisor_texts=["DONE"])

    result = app.run({"input": "开始"})

    assert result.state["final"] == "干完了"
    # 一次都没调度出去，所以 draft 不该被创建
    assert "draft" not in result.state


def test_decision_streaming_into_state_allows_resume() -> None:
    """调度决策是 state 的一部分，因此可以被检查点带走——这是选 B 落图上的理由。"""
    app, _, _ = build_app(supervisor_texts=["work", "DONE"])

    result = app.run({"input": "开始"})

    checkpoint = result.checkpoint()
    assert checkpoint["state"]["__supervisor_rounds"] == 2


# ---------------------------------------------------------------- 输出校验
def test_model_output_outside_whitelist_is_rejected() -> None:
    """模型胡说一个节点名时必须报错，不能就近匹配到某个候选。"""
    app, _, _ = build_app(supervisor_texts=["delete_everything"])

    with pytest.raises(AppError, match="不在白名单"):
        app.run({"input": "开始"})


def test_ambiguous_output_is_rejected() -> None:
    """同时提到多个候选说明输出有歧义，选第一个就是瞎猜。"""
    app, _, _ = build_app(supervisor_texts=["我觉得 work 和 review 都可以"])

    with pytest.raises(AppError, match="无法判定"):
        app.run({"input": "开始"})


def test_last_line_is_used_when_model_explains_first() -> None:
    app, _, _ = build_app(supervisor_texts=["先让工人干活吧\nwork", "DONE"])

    result = app.run({"input": "开始"})

    assert result.status == "done"


def test_blank_output_is_rejected() -> None:
    app, _, _ = build_app(supervisor_texts=["   "])

    with pytest.raises(AppError, match="空决策"):
        app.run({"input": "开始"})


# ---------------------------------------------------------------- 轮数上限
def test_round_limit_stops_endless_scheduling() -> None:
    """模型一直选 work 时，必须由轮数上限兜住，而不是靠 engine 的 loop_window。"""
    app, _, _ = build_app(supervisor_texts=["work"] * 20, max_rounds=3)

    with pytest.raises(AppError, match="最大轮数"):
        app.run({"input": "开始"})


def test_round_counter_rejects_corrupted_state() -> None:
    app, _, _ = build_app(supervisor_texts=["DONE"])

    with pytest.raises(AppError, match="非负整数"):
        app.run({"input": "开始", "__supervisor_rounds": "三"})


# ---------------------------------------------------------------- 提示词
def test_prompt_lists_candidates_and_descriptions() -> None:
    model = ScriptedModel("DONE")
    graph = GraphSpec(
        id="g",
        nodes=(
            NodeSpec(
                id="sup",
                type=SUPERVISOR_NODE_TYPE,
                config={
                    "agent": "boss",
                    "candidates": ["work"],
                    "descriptions": {"work": "负责具体执行"},
                },
            ),
        ),
        edges=(),
        entry="sup",
    )
    app = App(
        name="demo",
        graph=graph,
        agents=[AppAgent(name="boss", agent=agent("boss", model))],
    )

    app.run({"input": "任务"})

    prompt = model.calls[0][-1].text
    assert "work" in prompt and "负责具体执行" in prompt
    assert "DONE" in prompt


def test_prompt_truncates_huge_state() -> None:
    """整段对话塞进提示词会挤掉指令，必须截断。"""
    model = ScriptedModel("DONE")
    graph = GraphSpec(
        id="g",
        nodes=(NodeSpec(id="sup", type=SUPERVISOR_NODE_TYPE, config=supervisor_config()),),
        edges=(),
        entry="sup",
    )
    app = App(
        name="demo",
        graph=graph,
        agents=[AppAgent(name="boss", agent=agent("boss", model))],
    )

    app.run({"input": "x" * 5000})

    prompt = model.calls[0][-1].text
    assert "已截断" in prompt
    assert len(prompt) < 5000


def test_async_entry_runs_supervisor_too() -> None:
    app, _, _ = build_app(supervisor_texts=["work", "DONE"])

    result = asyncio.run(app.arun({"input": "开始"}))

    assert result.status == "done"
