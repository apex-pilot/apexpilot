"""A 层：工具调用序列对比（同输入跑两遍，看模型的工具行为有没有变）。

这一层不是「重放」，是**回归对比**。它依赖 B 层的 tape：没有 tape，两次运行的真实
模型输出不同，工具序列就没有可比基准。

判断点见 ``docs/实施/P3-执行重放-A层规格.md``，最容易做歪的三条在这里重申：

1. **只比调用，不比结果**。结果由工具实现决定；纳入比较后，改一行工具代码就会让
   diff 全是噪音，真正「模型变了」反而看不见。
2. **按顺序线性比，不重排、不对齐**。序列的语义就在顺序里（先查后写 ≠ 先写后查）；
   做 LCS 对齐会把「少调一次」摊成两处细微差异，比「第 3 位期望 search 实际 write」
   难读得多。
3. **只报首个分歧**。一旦错位，后面每对都不同，全列出来只是噪音。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from ..message import ToolCall
from ..model import ModelChunk

if TYPE_CHECKING:  # 只为类型：运行时不导入 agent，避免 agent ↔ replay 的耦合
    from ..agent import AgentEvent

__all__ = (
    "ArgumentChange",
    "ArgumentDiff",
    "DiffKind",
    "SequenceDiff",
    "SequenceError",
    "SequenceReport",
    "ToolStep",
    "compare_sequences",
    "tool_sequence",
    "tool_sequence_from_chunks",
)

#: 一次比较最多报这么多条参数差异。超了如实标 ``truncated``——巨型参数（整篇文档、
#: base64）一旦变化会刷出成百上千条路径，人就不看了；但截断必须可见，否则会被误读成
#: 「只有这 20 处不同」。
DEFAULT_MAX_DIFFS = 20

#: 这两个值用来判断「事件是不是工具调用」。不用 ``is EventType.TOOL_CALL`` 是为了
#: 不把 replay 绑在 agent 模块的枚举上——宿主自己产的事件只要形状对就能比。
_TOOL_CALL_TYPE = "tool_call"


class SequenceError(Exception):
    """序列层的错误（工具名为空、参数不是映射等）。"""


class DiffKind(StrEnum):
    """首个分歧的四种形态，各对应一类真实故障。"""

    NAME_CHANGED = "name_changed"
    """该调 A 调了 B：提示词 / 工具描述 / 模型版本变了。"""

    ARGUMENTS_CHANGED = "arguments_changed"
    """工具没换，参数变了：提示词或参数 schema 变了。"""

    MISSING = "missing"
    """基准有、这次没调：模型提前收尾（提示词、工具返回、步数预算）。"""

    EXTRA = "extra"
    """基准没有、这次多调了：常见于工具失败后的重试。"""


class ArgumentChange(StrEnum):
    """单条参数差异的类型。"""

    CHANGED = "changed"
    ADDED = "added"
    REMOVED = "removed"


def _freeze(value: Any) -> Any:
    """浅冻结顶层映射：ToolStep 不可变，但不想为嵌套结构付深拷贝的代价。"""
    if isinstance(value, Mapping):
        return MappingProxyType(dict(value))
    return value


@dataclass(frozen=True)
class ToolStep:
    """一次工具调用的可比形状。

    **不含 ``id``**：id 是每次运行的随机标识，比它必然 100% 不一致（判断点 5）。
    """

    name: str
    arguments: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise SequenceError(f"工具名必须是非空字符串，当前为 {self.name!r}")
        if not isinstance(self.arguments, Mapping):
            raise SequenceError(
                f"工具参数必须是映射，当前为 {type(self.arguments).__name__}"
            )
        object.__setattr__(self, "arguments", _freeze(self.arguments))

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "arguments": dict(self.arguments)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ToolStep:
        if not isinstance(data, Mapping):
            raise SequenceError(f"ToolStep 必须是映射，当前为 {type(data).__name__}")
        return cls(name=str(data.get("name", "") or ""), arguments=data.get("arguments") or {})


@dataclass(frozen=True)
class ArgumentDiff:
    """一条参数差异：路径 + 期望 + 实际。

    只报「参数不同」等于没定位——要能直接读到 ``arguments.query`` 从什么变成了什么。
    """

    path: str
    kind: ArgumentChange
    expected: Any = None
    actual: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "kind": self.kind.value,
            "expected": self.expected,
            "actual": self.actual,
        }


@dataclass(frozen=True)
class SequenceDiff:
    """首个分歧的证据。``expected`` 为 None 表示 actual 多了一次调用。"""

    index: int
    kind: DiffKind
    expected: ToolStep | None = None
    actual: ToolStep | None = None
    argument_diffs: tuple[ArgumentDiff, ...] = ()
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "kind": self.kind.value,
            "expected": None if self.expected is None else self.expected.to_dict(),
            "actual": None if self.actual is None else self.actual.to_dict(),
            "argument_diffs": [diff.to_dict() for diff in self.argument_diffs],
            "truncated": self.truncated,
        }


@dataclass(frozen=True)
class SequenceReport:
    """比较结论 + 证据。``match`` 给 CI 判定，``first_divergence`` 给人排障。

    ``match=True`` 时 ``first_divergence`` 必为 None；两边都没有工具调用也是合法的
    ``match=True``（``base_len = actual_len = 0``）。
    """

    match: bool
    base_len: int
    actual_len: int
    first_divergence: SequenceDiff | None = None

    def __post_init__(self) -> None:
        if self.match and self.first_divergence is not None:
            raise SequenceError("match=True 时不能带分歧证据：结论与证据必须一致")
        if not self.match and self.first_divergence is None:
            raise SequenceError("match=False 时必须给出首个分歧，否则调用方无从排障")

    def to_dict(self) -> dict[str, Any]:
        return {
            "match": self.match,
            "base_len": self.base_len,
            "actual_len": self.actual_len,
            "first_divergence": None
            if self.first_divergence is None
            else self.first_divergence.to_dict(),
        }


def _step_of(call: ToolCall) -> ToolStep:
    return ToolStep(name=call.name, arguments=dict(call.arguments))


def _is_tool_call_event(event: Any) -> bool:
    kind = getattr(event, "type", None)
    if kind is None:
        return False
    # StrEnum 的成员与字符串相等；宿主若给普通字符串也认
    return str(getattr(kind, "value", kind)) == _TOOL_CALL_TYPE


def tool_sequence(events: Iterable[AgentEvent]) -> tuple[ToolStep, ...]:
    """从 ``AgentEvent`` 流里提取工具调用序列（真实执行路径）。

    只认 ``tool_call`` 事件；``tool_result`` 不算——它是同一次调用的结果，不是新调用。
    """
    steps: list[ToolStep] = []
    for event in events:
        if not _is_tool_call_event(event):
            continue
        call = getattr(event, "tool_call", None)
        if call is not None:
            steps.append(_step_of(call))
    return tuple(steps)


def tool_sequence_from_chunks(chunks: Sequence[ModelChunk]) -> tuple[ToolStep, ...]:
    """从 ``ModelChunk`` 序列里提取（tape 回放路径）。

    tape 存的就是 chunks，所以拿「录下来的那次」当基准不需要回放整个 agent——
    这也是 B 层当初把 ``delta_tool_calls`` 一并存进去的原因。
    """
    steps: list[ToolStep] = []
    for chunk in chunks:
        for call in chunk.delta_tool_calls or ():
            steps.append(_step_of(call))
    return tuple(steps)


def _diff_arguments(
    expected: Any,
    actual: Any,
    *,
    max_diffs: int,
    path: str = "arguments",
) -> tuple[tuple[ArgumentDiff, ...], bool]:
    diffs: list[ArgumentDiff] = []
    truncated = False

    def full() -> bool:
        nonlocal truncated
        if len(diffs) >= max_diffs:
            truncated = True
            return True
        return False

    def walk(exp: Any, act: Any, where: str) -> None:
        if full():
            return

        if isinstance(exp, Mapping) and isinstance(act, Mapping):
            for key in sorted(set(exp) | set(act), key=str):
                if full():
                    return
                sub = f"{where}.{key}"
                if key not in exp:
                    diffs.append(ArgumentDiff(sub, ArgumentChange.ADDED, None, act[key]))
                elif key not in act:
                    diffs.append(ArgumentDiff(sub, ArgumentChange.REMOVED, exp[key], None))
                else:
                    walk(exp[key], act[key], sub)
            return

        if (
            isinstance(exp, Sequence)
            and isinstance(act, Sequence)
            and not isinstance(exp, (str, bytes))
            and not isinstance(act, (str, bytes))
        ):
            if len(exp) != len(act):
                diffs.append(
                    ArgumentDiff(f"{where}.length", ArgumentChange.CHANGED, len(exp), len(act))
                )
            for index, (left, right) in enumerate(zip(exp, act)):
                if full():
                    return
                walk(left, right, f"{where}[{index}]")
            return

        # bool 要单独判：Python 里 True == 1，混进来会让「开关从 true 变成 1」判定为相等
        if isinstance(exp, bool) or isinstance(act, bool):
            if exp is not act:
                diffs.append(ArgumentDiff(where, ArgumentChange.CHANGED, exp, act))
            return

        # 1 与 1.0 视为相等：JSON 里两者没有区别（判断点 7）
        if exp != act:
            diffs.append(ArgumentDiff(where, ArgumentChange.CHANGED, exp, act))

    walk(expected, actual, path)
    return tuple(diffs), truncated


def compare_sequences(
    base: Sequence[ToolStep],
    actual: Sequence[ToolStep],
    *,
    max_diffs: int = DEFAULT_MAX_DIFFS,
) -> SequenceReport:
    """按顺序线性比较，返回结论与首个分歧。

    ``max_diffs`` 是单个调用的参数差异上限；超了在 ``SequenceDiff.truncated`` 标记。
    """
    if max_diffs < 1:
        raise SequenceError(f"max_diffs 至少为 1，当前 {max_diffs}")

    base_steps = tuple(base)
    actual_steps = tuple(actual)

    for index in range(max(len(base_steps), len(actual_steps))):
        expected = base_steps[index] if index < len(base_steps) else None
        found = actual_steps[index] if index < len(actual_steps) else None

        if expected is None:
            return SequenceReport(
                match=False,
                base_len=len(base_steps),
                actual_len=len(actual_steps),
                first_divergence=SequenceDiff(
                    index=index, kind=DiffKind.EXTRA, actual=found
                ),
            )
        if found is None:
            return SequenceReport(
                match=False,
                base_len=len(base_steps),
                actual_len=len(actual_steps),
                first_divergence=SequenceDiff(
                    index=index, kind=DiffKind.MISSING, expected=expected
                ),
            )
        if expected.name != found.name:
            # 一步探测只在长度不等时启用：等长时插入与删除互相抵消，只可能是换工具/重排，
            # 强行探测会得到「第 0 位多调了 write」这种明知道本来就在序列里的结论。
            if (
                len(actual_steps) > len(base_steps)
                and index + 1 < len(actual_steps)
                and actual_steps[index + 1].name == expected.name
            ):
                return SequenceReport(
                    match=False,
                    base_len=len(base_steps),
                    actual_len=len(actual_steps),
                    first_divergence=SequenceDiff(
                        index=index, kind=DiffKind.EXTRA, actual=found
                    ),
                )
            if (
                len(base_steps) > len(actual_steps)
                and index + 1 < len(base_steps)
                and base_steps[index + 1].name == found.name
            ):
                return SequenceReport(
                    match=False,
                    base_len=len(base_steps),
                    actual_len=len(actual_steps),
                    first_divergence=SequenceDiff(
                        index=index, kind=DiffKind.MISSING, expected=expected
                    ),
                )
            return SequenceReport(
                match=False,
                base_len=len(base_steps),
                actual_len=len(actual_steps),
                first_divergence=SequenceDiff(
                    index=index,
                    kind=DiffKind.NAME_CHANGED,
                    expected=expected,
                    actual=found,
                ),
            )

        diffs, truncated = _diff_arguments(
            expected.arguments, found.arguments, max_diffs=max_diffs
        )
        if diffs:
            return SequenceReport(
                match=False,
                base_len=len(base_steps),
                actual_len=len(actual_steps),
                first_divergence=SequenceDiff(
                    index=index,
                    kind=DiffKind.ARGUMENTS_CHANGED,
                    expected=expected,
                    actual=found,
                    argument_diffs=diffs,
                    truncated=truncated,
                ),
            )

    return SequenceReport(
        match=True,
        base_len=len(base_steps),
        actual_len=len(actual_steps),
    )
