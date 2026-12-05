"""``app.group`` 的验证。

重点是角色不错乱（每个 agent 都以为自己在回应别人，而不是看到自己说过的话）
和必须有终止条件。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest

from apexpilot.agentkit.agent import Agent
from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import BaseModelProvider, ModelCapabilities, ModelChunk
from apexpilot.kernel import GraphSpec, NodeSpec
from apexpilot.modules.app import (
    GROUP_NODE_TYPE,
    App,
    AppAgent,
    AppError,
    GroupNodeConfig,
    InvalidNodeConfigError,
    UnknownAgentError,
)


class ScriptedModel(BaseModelProvider):
    def __init__(self, *texts: str, fallback: str = "发言") -> None:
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


def build_group(
    *,
    a_texts: Sequence[str] = (),
    b_texts: Sequence[str] = (),
    max_turns: int = 4,
    stop_token: str = "[DONE]",
    transcript_key: str = "transcript",
) -> tuple[App, ScriptedModel, ScriptedModel]:
    a_model = ScriptedModel(*a_texts, fallback="A 的意见")
    b_model = ScriptedModel(*b_texts, fallback="B 的意见")
    graph = GraphSpec(
        id="g",
        nodes=(
            NodeSpec(
                id="discuss",
                type=GROUP_NODE_TYPE,
                config={
                    "participants": ["a", "b"],
                    "input_key": "input",
                    "output_key": "output",
                    "transcript_key": transcript_key,
                    "max_turns": max_turns,
                    "stop_token": stop_token,
                },
            ),
        ),
        edges=(),
        entry="discuss",
    )
    app = App(
        name="demo",
        graph=graph,
        agents=[
            AppAgent(name="a", agent=agent("a", a_model)),
            AppAgent(name="b", agent=agent("b", b_model)),
        ],
    )
    return app, a_model, b_model


# ---------------------------------------------------------------- 配置
def test_config_requires_participants() -> None:
    with pytest.raises(InvalidNodeConfigError, match="participants"):
        GroupNodeConfig.from_mapping({"input_key": "x"})


def test_config_rejects_empty_participants() -> None:
    with pytest.raises(InvalidNodeConfigError, match="不能为空"):
        GroupNodeConfig(participants=())


def test_config_rejects_duplicate_participants() -> None:
    with pytest.raises(InvalidNodeConfigError, match="重复"):
        GroupNodeConfig(participants=("a", "a"))


def test_config_rejects_zero_turns() -> None:
    with pytest.raises(InvalidNodeConfigError, match="max_turns"):
        GroupNodeConfig(participants=("a",), max_turns=0)


# ---------------------------------------------------------------- 轮流发言
def test_participants_take_turns_in_order() -> None:
    app, a_model, b_model = build_group(max_turns=3)

    app.run({"input": "讨论一下"})

    # 3 轮：a, b, a
    assert len(a_model.calls) == 2
    assert len(b_model.calls) == 1


def test_each_speaker_sees_previous_turns() -> None:
    """第二位必须能看到第一位的发言，否则「协作」不成立。"""
    app, _, b_model = build_group(a_texts=["我认为应该先做 A"], max_turns=2)

    app.run({"input": "讨论一下"})

    prompt = b_model.calls[0][-1].text
    assert "我认为应该先做 A" in prompt
    assert "[a]" in prompt


def test_speaker_is_told_its_own_name() -> None:
    """角色不能错乱：每位发言人都该知道现在轮到自己。"""
    app, a_model, b_model = build_group(max_turns=2)

    app.run({"input": "讨论"})

    assert "现在轮到你（a）" in a_model.calls[0][-1].text
    assert "现在轮到你（b）" in b_model.calls[0][-1].text


def test_first_turn_has_no_history_section() -> None:
    app, a_model, _ = build_group(max_turns=1)

    app.run({"input": "讨论"})

    assert "【已有发言】" not in a_model.calls[0][-1].text


# ---------------------------------------------------------------- 收敛
def test_stop_token_ends_the_discussion() -> None:
    app, a_model, b_model = build_group(
        a_texts=["我同意 [DONE]"], b_texts=["我不该被叫到"], max_turns=6
    )

    result = app.run({"input": "讨论"})

    assert len(a_model.calls) == 1
    assert len(b_model.calls) == 0
    assert "DONE" in result.state["output"]


def test_max_turns_is_the_hard_stop() -> None:
    """模型永远不会自己收敛时，轮数上限必须兜住。"""
    app, a_model, b_model = build_group(max_turns=5)

    app.run({"input": "讨论"})

    assert len(a_model.calls) + len(b_model.calls) == 5


def test_empty_stop_token_disables_early_stop() -> None:
    app, a_model, b_model = build_group(
        a_texts=["[DONE]"], max_turns=4, stop_token=""
    )

    app.run({"input": "讨论"})

    assert len(a_model.calls) + len(b_model.calls) == 4


# ---------------------------------------------------------------- 输出
def test_transcript_records_every_turn() -> None:
    app, _, _ = build_group(max_turns=2)

    result = app.run({"input": "讨论"})

    transcript = result.state["transcript"]
    assert len(transcript) == 2
    assert transcript[0].startswith("[a] ")
    assert transcript[1].startswith("[b] ")


def test_transcript_can_be_disabled() -> None:
    app, _, _ = build_group(max_turns=2, transcript_key="")

    result = app.run({"input": "讨论"})

    assert "transcript" not in result.state


def test_output_is_last_speaker_text() -> None:
    app, _, _ = build_group(b_texts=["B 的结论"], max_turns=2)

    result = app.run({"input": "讨论"})

    assert result.state["output"] == "B 的结论"


# ---------------------------------------------------------------- 失败
def test_empty_topic_is_rejected() -> None:
    app, _, _ = build_group(max_turns=2)

    with pytest.raises(AppError, match="不存在或为空"):
        app.run({"input": "   "})


def test_unknown_participant_fails_before_any_turn() -> None:
    """跑到第 3 轮才发现某人没注册，前几轮的 token 就白烧了。"""
    graph = GraphSpec(
        id="g",
        nodes=(
            NodeSpec(
                id="discuss",
                type=GROUP_NODE_TYPE,
                config={"participants": ["a", "ghost"], "max_turns": 4},
            ),
        ),
        edges=(),
        entry="discuss",
    )
    model = ScriptedModel()
    app = App(
        name="demo",
        graph=graph,
        agents=[AppAgent(name="a", agent=agent("a", model))],
    )

    with pytest.raises(UnknownAgentError):
        app.run({"input": "讨论"})

    # 一次都没跑
    assert len(model.calls) == 0
