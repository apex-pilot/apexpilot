"""``agentkit/replay/sequence.py``：工具调用序列对比（执行重放的 A 层）。

断言按规格 §2 的十二条判断点组织。最要紧的四条：

1. 只比调用不比结果（结果变了不算分歧）；
2. 顺序错了就是分歧（不做集合比较）；
3. 中段多一个调用时，首个分歧就是「多出来的那个位置」（不做 LCS 对齐）；
4. tape 里本来就有 tool_calls，A 层不改格式也能直接读（端到端那条）。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest

from apexpilot.agentkit import (
    AgentEvent,
    ArgumentChange,
    DiffKind,
    EventType,
    FileTapeStore,
    Message,
    ModelChunk,
    SequenceError,
    SequenceReport,
    TapeMode,
    TapeProvider,
    ToolCall,
    ToolStep,
    compare_sequences,
    tool_sequence,
    tool_sequence_from_chunks,
)
from apexpilot.agentkit.model import BaseModelProvider, ModelCapabilities


def step(name: str, **arguments: Any) -> ToolStep:
    return ToolStep(name=name, arguments=arguments)


# ---------------------------------------------------------------- 提取：两个入口
def _agent_events() -> list[AgentEvent]:
    return [
        AgentEvent(type=EventType.MODEL_START, step=1),
        AgentEvent(type=EventType.TEXT_DELTA, step=1, text="我先查一下"),
        AgentEvent(
            type=EventType.TOOL_CALL,
            step=1,
            tool_call=ToolCall(id="call_1", name="search", arguments={"query": "保留策略"}),
        ),
        AgentEvent(
            type=EventType.TOOL_RESULT, step=1, tool_call=ToolCall(id="call_1", name="search")
        ),
        AgentEvent(
            type=EventType.TOOL_CALL,
            step=2,
            tool_call=ToolCall(
                id="call_2", name="write", arguments={"path": "/tmp/a", "text": "x"}
            ),
        ),
        AgentEvent(type=EventType.FINAL, step=3, message=Message.assistant("好了")),
    ]


def test_tool_sequence_reads_tool_call_events_only() -> None:
    """``tool_result`` 不是新调用：把结果也算进来会让序列长度翻倍。"""
    steps = tool_sequence(_agent_events())

    assert [item.name for item in steps] == ["search", "write"]
    assert dict(steps[0].arguments) == {"query": "保留策略"}
    assert dict(steps[1].arguments) == {"path": "/tmp/a", "text": "x"}


def test_tool_sequence_ignores_events_without_call() -> None:
    """形状对但没带 tool_call 的事件不该崩，也不该产出空步骤。"""
    events = [AgentEvent(type=EventType.TOOL_CALL, step=1)]
    assert tool_sequence(events) == ()


def test_tool_sequence_accepts_plain_string_type() -> None:
    """宿主自己产的事件只要 ``type == "tool_call"`` 就能比，不绑 SDK 的枚举。"""

    class _Event:
        type = "tool_call"
        tool_call = ToolCall(id="c", name="echo", arguments={"text": "hi"})

    assert [item.name for item in tool_sequence([_Event()])] == ["echo"]


def test_tool_sequence_from_chunks_collects_multi_calls() -> None:
    """一条 chunk 里可以带多个 call（并行调用），顺序按出现顺序。"""
    chunks = [
        ModelChunk(delta_text=""),
        ModelChunk(
            delta_tool_calls=(
                ToolCall(id="a", name="search", arguments={"query": "q1"}),
                ToolCall(id="b", name="now", arguments={}),
            )
        ),
    ]
    steps = tool_sequence_from_chunks(chunks)

    assert [item.name for item in steps] == ["search", "now"]


# ---------------------------------------------------------------- 比较：结论
def test_empty_sequences_match() -> None:
    """两边都没调工具是合法结果（判断点 8），不是「没验证」。"""
    report = compare_sequences((), ())

    assert report.match is True
    assert (report.base_len, report.actual_len) == (0, 0)
    assert report.first_divergence is None


def test_identical_sequences_match() -> None:
    base = [step("search", query="q"), step("write", path="/tmp/a")]
    report = compare_sequences(base, list(base))

    assert report.match is True
    assert report.first_divergence is None


def test_order_change_is_a_divergence() -> None:
    """先查后写 ≠ 先写后查：顺序变了必须报分歧（判断点 2）。"""
    report = compare_sequences(
        [step("search"), step("write")],
        [step("write"), step("search")],
    )

    assert report.match is False
    assert report.first_divergence is not None
    assert report.first_divergence.kind is DiffKind.NAME_CHANGED
    assert report.first_divergence.index == 0


def test_name_changed_reports_both_sides() -> None:
    report = compare_sequences([step("search", query="q")], [step("write", text="x")])

    assert report.match is False
    assert report.first_divergence is not None
    diff = report.first_divergence
    assert diff.kind is DiffKind.NAME_CHANGED
    assert diff.expected is not None and diff.expected.name == "search"
    assert diff.actual is not None and diff.actual.name == "write"


def test_missing_call_points_at_its_index() -> None:
    report = compare_sequences([step("a"), step("b")], [step("a")])

    assert report.match is False
    assert report.first_divergence is not None
    assert report.first_divergence.index == 1
    assert report.first_divergence.kind is DiffKind.MISSING
    assert report.first_divergence.actual is None


def test_extra_call_points_at_its_index() -> None:
    """中段多一个调用：首个分歧就是它的位置，后面不再逐对报错（判断点 3/4）。"""
    report = compare_sequences(
        [step("search", query="q"), step("write", path="/tmp/a")],
        [step("search", query="q"), step("now"), step("write", path="/tmp/a")],
    )

    assert report.match is False
    assert report.first_divergence is not None
    assert report.first_divergence.index == 1
    assert report.first_divergence.kind is DiffKind.EXTRA
    assert report.first_divergence.expected is None


def test_mid_sequence_deletion_is_missing() -> None:
    """中段少一个调用：一步探测把「少调了 now」说出来，而不是「该调 now 调了 write」。"""
    report = compare_sequences(
        [step("search", query="q"), step("now"), step("write", path="/tmp/a")],
        [step("search", query="q"), step("write", path="/tmp/a")],
    )

    assert report.match is False
    assert report.first_divergence is not None
    assert (report.first_divergence.index, report.first_divergence.kind) == (1, DiffKind.MISSING)


def test_equal_length_mismatch_stays_name_changed() -> None:
    """等长时不探测（判断点 13）：插入与删除互相抵消，只可能是换了工具。"""
    report = compare_sequences(
        [step("search", query="q"), step("write", path="/tmp/a")],
        [step("search", query="q"), step("now")],
    )

    assert report.match is False
    assert report.first_divergence is not None
    assert report.first_divergence.kind is DiffKind.NAME_CHANGED


# ---------------------------------------------------------------- 比较：参数深比较
def test_argument_change_reports_path() -> None:
    report = compare_sequences(
        [step("search", query="保留策略")],
        [step("search", query="保留多久")],
    )

    assert report.match is False
    assert report.first_divergence is not None
    diff = report.first_divergence
    assert diff.kind is DiffKind.ARGUMENTS_CHANGED
    assert len(diff.argument_diffs) == 1
    single = diff.argument_diffs[0]
    assert single.path == "arguments.query"
    assert single.kind is ArgumentChange.CHANGED
    assert (single.expected, single.actual) == ("保留策略", "保留多久")


def test_nested_argument_path_is_readable() -> None:
    report = compare_sequences(
        [step("write", payload={"meta": {"tag": "a"}})],
        [step("write", payload={"meta": {"tag": "b"}})],
    )

    assert report.first_divergence is not None
    assert report.first_divergence.argument_diffs[0].path == "arguments.payload.meta.tag"


def test_added_and_removed_keys_are_distinguished() -> None:
    report = compare_sequences(
        [step("write", path="/tmp/a")],
        [step("write", text="x")],
    )

    assert report.first_divergence is not None
    kinds = {diff.path: diff.kind for diff in report.first_divergence.argument_diffs}
    assert kinds["arguments.path"] is ArgumentChange.REMOVED
    assert kinds["arguments.text"] is ArgumentChange.ADDED


def test_list_length_change_is_reported_once() -> None:
    report = compare_sequences(
        [step("write", items=[1, 2])],
        [step("write", items=[1])],
    )

    assert report.first_divergence is not None
    paths = [diff.path for diff in report.first_divergence.argument_diffs]
    assert paths == ["arguments.items.length"]


def test_int_and_float_are_equal() -> None:
    """JSON 里 1 与 1.0 没区别（判断点 7）：报成分歧只会制造假回归。"""
    assert compare_sequences([step("set", n=1)], [step("set", n=1.0)]).match is True


def test_bool_and_int_are_not_equal() -> None:
    """Python 里 True == 1，但语义上「开关」和「计数」不是一回事。"""
    report = compare_sequences([step("set", flag=True)], [step("set", flag=1)])

    assert report.match is False


def test_diff_limit_marks_truncated() -> None:
    """超上限必须如实标 truncated，否则会被误读成「只有这几处不同」（判断点 10）。"""
    base = [step("write", payload={f"k{i}": i for i in range(30)})]
    actual = [step("write", payload={f"k{i}": -i for i in range(30)})]

    report = compare_sequences(base, actual, max_diffs=5)

    assert report.first_divergence is not None
    assert len(report.first_divergence.argument_diffs) == 5
    assert report.first_divergence.truncated is True


def test_diff_limit_must_be_positive() -> None:
    with pytest.raises(SequenceError, match="max_diffs"):
        compare_sequences([], [], max_diffs=0)


# ---------------------------------------------------------------- 形状与不变式
def test_tool_step_rejects_empty_name() -> None:
    with pytest.raises(SequenceError, match="工具名"):
        ToolStep(name="  ")


def test_tool_step_rejects_non_mapping_arguments() -> None:
    with pytest.raises(SequenceError, match="参数必须是映射"):
        ToolStep(name="search", arguments=["not", "a", "mapping"])  # type: ignore[arg-type]


def test_tool_step_is_immutable() -> None:
    item = ToolStep(name="search", arguments={"query": "q"})
    with pytest.raises(TypeError):
        item.arguments["query"] = "changed"  # type: ignore[index]


def test_report_rejects_inconsistent_conclusion() -> None:
    """结论与证据必须一致：match=True 却带分歧，说明构建逻辑写错了。"""
    diff = compare_sequences([step("a")], [step("b")]).first_divergence
    with pytest.raises(SequenceError, match="match=True"):
        SequenceReport(match=True, base_len=1, actual_len=1, first_divergence=diff)
    with pytest.raises(SequenceError, match="match=False"):
        SequenceReport(match=False, base_len=1, actual_len=1)


def test_to_dict_is_json_friendly() -> None:
    """面板与 HTTP 都靠 to_dict：枚举必须是字符串，不能漏出 StrEnum 实例。"""
    report = compare_sequences([step("search", query="a")], [step("search", query="b")])

    payload = report.to_dict()
    assert payload["match"] is False
    assert payload["first_divergence"]["kind"] == "arguments_changed"
    assert payload["first_divergence"]["argument_diffs"][0]["kind"] == "changed"
    assert payload["first_divergence"]["expected"] == {
        "name": "search",
        "arguments": {"query": "a"},
    }


# ---------------------------------------------------------------- 端到端：tape 里就有 tool_calls
class _ToolCallingProvider(BaseModelProvider):
    """发一次工具调用的 provider：证明 A 层能直接拿 tape 当基准（判断点 12）。"""

    model_id = "mock/tools"

    def __init__(self) -> None:
        self.calls = 0

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities(supports_tools=True)

    async def _astream(
        self, messages: Sequence[Message], *, tools: Any = (), **options: Any
    ) -> AsyncIterator[ModelChunk]:
        self.calls += 1
        yield ModelChunk(
            delta_tool_calls=(
                ToolCall(id="call_1", name="search", arguments={"query": "保留策略"}),
                ToolCall(id="call_2", name="now", arguments={}),
            )
        )


def test_sequence_can_be_read_back_from_tape(tmp_path: Any) -> None:
    """录一次带工具调用的响应，再从 tape 里读回序列当基准——不需要改 tape 格式。"""
    import asyncio

    store = FileTapeStore(tmp_path / "tape.json")
    recorder = TapeProvider(
        _ToolCallingProvider(), store, mode=TapeMode.RECORD, model_id="mock/tools"
    )
    asyncio.run(recorder.ainvoke([Message.user("查一下保留策略")]))

    keys = store.keys()
    assert len(keys) == 1
    entry = store.get(keys[0])
    assert entry is not None

    baseline = tool_sequence_from_chunks(entry.chunks)
    assert [item.name for item in baseline] == ["search", "now"]
    assert dict(baseline[0].arguments) == {"query": "保留策略"}

    # 与「这次跑出来的序列」比：完全一致时 match
    assert compare_sequences(baseline, baseline).match is True

    # 少了一次调用就会被抓到 index=1
    report = compare_sequences(baseline, baseline[:1])
    assert report.match is False
    assert report.first_divergence is not None
    assert (report.first_divergence.index, report.first_divergence.kind) == (1, DiffKind.MISSING)
