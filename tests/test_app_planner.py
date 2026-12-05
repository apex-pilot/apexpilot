"""``app.planner`` / ``app.aggregate`` 的验证。

重点是拆解结果的解析鲁棒性（模型经常无视格式要求）和动态扇出确实并行执行。
"""

from __future__ import annotations

import operator
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest

from apexpilot.agentkit.agent import Agent
from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import BaseModelProvider, ModelCapabilities, ModelChunk
from apexpilot.kernel import EdgeSpec, GraphSpec, NodeSpec
from apexpilot.modules.app import (
    AGENT_NODE_TYPE,
    AGGREGATE_NODE_TYPE,
    PLANNER_NODE_TYPE,
    AggregateNodeConfig,
    App,
    AppAgent,
    AppError,
    InvalidNodeConfigError,
    PlannerNodeConfig,
)
from apexpilot.modules.app.planner import _parse_tasks


class ScriptedModel(BaseModelProvider):
    def __init__(self, *texts: str, fallback: str = "结果") -> None:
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


def planner_config(**overrides: Any) -> PlannerNodeConfig:
    base: dict[str, Any] = {"agent": "planner", "target": "work"}
    base.update(overrides)
    return PlannerNodeConfig(**base)


# ---------------------------------------------------------------- 配置
def test_planner_config_requires_target() -> None:
    with pytest.raises(InvalidNodeConfigError, match="target"):
        PlannerNodeConfig.from_mapping({"agent": "planner"})


def test_planner_config_rejects_zero_tasks() -> None:
    with pytest.raises(InvalidNodeConfigError, match="max_tasks"):
        PlannerNodeConfig(agent="planner", target="work", max_tasks=0)


def test_aggregate_config_requires_agent() -> None:
    with pytest.raises(InvalidNodeConfigError, match="agent"):
        AggregateNodeConfig.from_mapping({"items_key": "results"})


# ---------------------------------------------------------------- 拆解解析
def test_parses_json_array() -> None:
    tasks = _parse_tasks('["甲", "乙", "丙"]', planner_config())

    assert tasks == ("甲", "乙", "丙")


def test_parses_json_inside_code_fence() -> None:
    """模型输出 JSON 时几乎总会包一层 ```，不剥掉就解析失败。"""
    tasks = _parse_tasks('```json\n["甲", "乙"]\n```', planner_config())

    assert tasks == ("甲", "乙")


def test_parses_dash_list_when_model_ignores_json() -> None:
    tasks = _parse_tasks("- 甲\n- 乙\n- 丙", planner_config())

    assert tasks == ("甲", "乙", "丙")


def test_parses_numbered_list() -> None:
    tasks = _parse_tasks("1. 甲\n2. 乙\n3) 丙", planner_config())

    assert tasks == ("甲", "乙", "丙")


def test_number_at_start_of_task_is_preserved() -> None:
    """「2024 年的报告」不能被当成列表标记削成「年的报告」。"""
    tasks = _parse_tasks("- 2024 年的报告\n- 2025 年的报告", planner_config())

    assert tasks == ("2024 年的报告", "2025 年的报告")


def test_empty_plan_is_rejected() -> None:
    """空拆解不能被当成「任务已完成」——那会让整个流程静默跳过。"""
    with pytest.raises(AppError, match="空拆解"):
        _parse_tasks("   ", planner_config())


def test_plan_exceeding_limit_is_rejected() -> None:
    with pytest.raises(AppError, match="超过上限"):
        _parse_tasks('["a", "b", "c"]', planner_config(max_tasks=2))


# ---------------------------------------------------------------- 端到端
def build_split_app(
    plan_text: str, *, max_tasks: int = 8
) -> tuple[App, ScriptedModel, ScriptedModel, ScriptedModel]:
    plan_model = ScriptedModel(plan_text)
    worker_model = ScriptedModel(fallback="子结果")
    agg_model = ScriptedModel("合并答案")

    graph = GraphSpec(
        id="g",
        nodes=(
            NodeSpec(
                id="plan",
                type=PLANNER_NODE_TYPE,
                config={"agent": "planner", "target": "work", "max_tasks": max_tasks},
            ),
            NodeSpec(
                id="work",
                type=AGENT_NODE_TYPE,
                config={
                    "agent": "worker",
                    "input_key": "input",
                    "output_key": "results",
                    "as_list": True,
                },
            ),
            NodeSpec(
                id="agg",
                type=AGGREGATE_NODE_TYPE,
                config={"agent": "summarizer", "items_key": "results", "output_key": "final"},
            ),
        ),
        edges=(
            EdgeSpec(source="plan", target="work"),
            EdgeSpec(source="plan", target="agg"),
            EdgeSpec(source="work", target="agg"),
        ),
        entry="plan",
    )
    app = App(
        name="demo",
        graph=graph,
        agents=[
            AppAgent(name="planner", agent=agent("planner", plan_model)),
            AppAgent(name="worker", agent=agent("worker", worker_model)),
            AppAgent(name="summarizer", agent=agent("summarizer", agg_model)),
        ],
        reducers={"results": operator.add},
    )
    return app, plan_model, worker_model, agg_model


def test_planner_fans_out_and_aggregates() -> None:
    app, _, worker_model, agg_model = build_split_app('["甲", "乙", "丙"]')

    result = app.run({"input": "写一份报告", "results": []})

    # 三个子任务各跑了一次 worker
    assert len(worker_model.calls) == 3
    # reducer 把三个分支合并成列表
    assert result.state["results"] == ["子结果", "子结果", "子结果"]
    # 汇总节点产出最终答案
    assert result.state["final"] == "合并答案"
    # 汇总只执行一次，不是每个分支一次
    assert len(agg_model.calls) == 1


def test_branch_count_follows_model_output() -> None:
    """分支数量由模型输出在运行期决定，不是图上写死的。"""
    app, _, worker_model, _ = build_split_app('["一", "二"]')

    app.run({"input": "任务", "results": []})

    assert len(worker_model.calls) == 2


def test_subtask_reaches_each_branch() -> None:
    """Send 的 arg 必须真的进了分支 state，否则每个 worker 处理的是同一个任务。"""
    app, _, worker_model, _ = build_split_app('["子任务甲", "子任务乙"]')

    app.run({"input": "总任务", "results": []})

    prompts = [call[-1].text for call in worker_model.calls]
    assert any("子任务甲" in text for text in prompts)
    assert any("子任务乙" in text for text in prompts)


def test_aggregate_reports_missing_results() -> None:
    """reducer 没配到 items_key 时，汇总节点要给出可定位的错误。"""
    plan_model = ScriptedModel('["甲"]')
    agg_model = ScriptedModel("答案")
    graph = GraphSpec(
        id="g",
        nodes=(
            NodeSpec(
                id="plan",
                type=PLANNER_NODE_TYPE,
                config={"agent": "planner", "target": "work"},
            ),
            NodeSpec(
                id="work",
                type=AGENT_NODE_TYPE,
                config={"agent": "worker", "input_key": "input", "output_key": "results"},
            ),
            NodeSpec(
                id="agg",
                type=AGGREGATE_NODE_TYPE,
                config={"agent": "summarizer", "items_key": "results", "output_key": "final"},
            ),
        ),
        edges=(
            EdgeSpec(source="plan", target="work"),
            EdgeSpec(source="plan", target="agg"),
            EdgeSpec(source="work", target="agg"),
        ),
        entry="plan",
    )
    app = App(
        name="demo",
        graph=graph,
        agents=[
            AppAgent(name="planner", agent=agent("planner", plan_model)),
            AppAgent(name="worker", agent=agent("worker", ScriptedModel("结果"))),
            AppAgent(name="summarizer", agent=agent("summarizer", agg_model)),
        ],
        # 故意不配 reducer：分支写的字符串会互相覆盖，agg 拿到的不是列表
    )

    with pytest.raises(AppError, match="非空列表"):
        app.run({"input": "任务"})


def test_planner_rejects_empty_input() -> None:
    app, _, _, _ = build_split_app('["甲"]')

    with pytest.raises(AppError, match="不存在或为空"):
        app.run({"input": "", "results": []})


def test_plan_prompt_mentions_limit() -> None:
    app, plan_model, _, _ = build_split_app('["甲"]', max_tasks=3)

    app.run({"input": "任务", "results": []})

    assert "最多拆成 3 个子任务" in plan_model.calls[0][-1].text
