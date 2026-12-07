"""结构化输出（Q-20）的契约。

守四件事：

* **校验失败绝不返回半成品**——抛错并带上原始文本（排障靠它）；
* **降级链可观测**：走了 ``json_schema`` / ``json_object`` / 提示词兜底，结果里要能看出来；
* **修复次数有上限**，用尽即失败，不无限重试；
* **流式与结构化互斥**，装配期就报错。
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Sequence

import pytest

from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import BaseModelProvider, ModelCapabilities, ModelChunk
from apexpilot.agentkit.structured import (
    ResponseFormat,
    StructuredOutputError,
    StructuredRequiresNonStreamError,
    StructuredRunner,
    parse_json_text,
    validate_json,
)

SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["title", "score"],
    "properties": {
        "title": {"type": "string", "minLength": 1},
        "score": {"type": "number", "minimum": 0, "maximum": 10},
        "tags": {"type": "array", "items": {"type": "string"}},
    },
}

GOOD = '{"title": "路测", "score": 8.5, "tags": ["a", "b"]}'


class _Script(BaseModelProvider):
    """按调用次序吐预设文本，并记录每次收到的 messages。"""

    def __init__(self, script: Sequence[str], *, structured_output: str = "json_schema") -> None:
        self._script = list(script)
        self._caps = ModelCapabilities(structured_output=structured_output)
        self.calls: list[list[Message]] = []

    @property
    def model_id(self) -> str:
        return "stub-model"

    @property
    def capabilities(self) -> ModelCapabilities:
        return self._caps

    async def _astream(
        self,
        messages: tuple[Message, ...],
        *,
        tools: tuple[Any, ...],
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        self.calls.append(list(messages))
        text = self._script.pop(0) if self._script else ""
        yield ModelChunk(delta_text=text, finish_reason="stop")


def test_validate_json_reports_paths_not_just_failure() -> None:
    errors = validate_json({"score": 11}, SCHEMA)
    assert any("title" in error and "必填" in error for error in errors)
    assert any("$" in error and "score" in error for error in errors)

    assert validate_json({"title": "x", "score": 3}, SCHEMA) == []


def test_validate_json_checks_items_and_types() -> None:
    errors = validate_json({"title": "x", "score": 1, "tags": ["ok", 2]}, SCHEMA)
    assert any("tags[1]" in error for error in errors)


def test_parse_tolerates_markdown_fence() -> None:
    """模型把 JSON 包在 ``` 里是常态，容忍它比报错更实用。"""
    assert parse_json_text('```json\n{"a": 1}\n```') == {"a": 1}


async def test_runner_returns_validated_value_with_via() -> None:
    runner = StructuredRunner(_Script([GOOD]), ResponseFormat(schema=SCHEMA))
    result = await runner.ainvoke([Message.user("给我结构化结果")])

    assert result.value == {"title": "路测", "score": 8.5, "tags": ["a", "b"]}
    assert result.via == "json_schema"
    assert result.repairs == 0
    assert result.meta["structured"]["via"] == "json_schema"


async def test_runner_repairs_once_then_succeeds() -> None:
    provider = _Script(["不是 JSON", GOOD])
    runner = StructuredRunner(provider, ResponseFormat(schema=SCHEMA))
    result = await runner.ainvoke([Message.user("给我结构化结果")])

    assert result.repairs == 1
    assert len(provider.calls) == 2
    # 修复请求必须把原文和错误回灌，否则模型不知道错在哪
    repair_turn = provider.calls[1][-1].text or ""
    assert "不符合要求" in repair_turn and "JSON" in repair_turn


async def test_runner_gives_up_after_repair_budget() -> None:
    provider = _Script(["坏", "还是坏"])
    runner = StructuredRunner(provider, ResponseFormat(schema=SCHEMA, repair_attempts=1))

    with pytest.raises(StructuredOutputError) as excinfo:
        await runner.ainvoke([Message.user("给我结构化结果")])

    err = excinfo.value
    assert err.code == "structured_output_invalid"
    assert err.text == "还是坏"  # 原始文本必须带出来
    assert err.errors  # 校验错误也要带
    assert len(provider.calls) == 2  # 1 次首调 + 1 次修复，不多调


async def test_runner_falls_back_to_prompt_when_provider_has_no_native_support() -> None:
    provider = _Script([GOOD], structured_output="none")
    runner = StructuredRunner(provider, ResponseFormat(schema=SCHEMA))
    result = await runner.ainvoke([Message.user("给我结构化结果")])

    assert result.via == "none"
    # 降级路径必须把 schema 说给模型听
    assert "JSON Schema" in (provider.calls[0][-1].text or "")


async def test_json_object_capability_downgrades_from_schema() -> None:
    provider = _Script([GOOD], structured_output="json_object")
    runner = StructuredRunner(provider, ResponseFormat(schema=SCHEMA))
    result = await runner.ainvoke([Message.user("给我结构化结果")])
    assert result.via == "json_object"


def test_streaming_plus_structured_is_a_config_error() -> None:
    runner = StructuredRunner(_Script([GOOD]), ResponseFormat(schema=SCHEMA))
    with pytest.raises(StructuredRequiresNonStreamError):
        runner.astream([Message.user("hi")])


def test_response_format_validates_itself() -> None:
    with pytest.raises(ValueError):
        ResponseFormat(kind="json_schema")  # 没给 schema
    with pytest.raises(ValueError):
        ResponseFormat(kind="yaml")
    with pytest.raises(ValueError):
        ResponseFormat(schema=SCHEMA, repair_attempts=-1)


def test_disabled_format_is_rejected_by_runner() -> None:
    with pytest.raises(ValueError):
        StructuredRunner(_Script([GOOD]), ResponseFormat(kind="none"))
