"""上下文组装：预算、优先级、可解释的裁剪台账。

三件事，缺一件就会在线上出问题：

- **预算**：一次调用能吃多少 token 是硬上限。组装完才发现超了，只能丢掉刚拼好的东西，
  而且丢什么已经不受控。
- **优先级**：不是所有上下文等价。系统提示丢了会答非所问，一条召回的记忆丢了只是少点
  参考——两者不能由"谁先来"决定。
- **台账**：调用方必须能回答「这一轮为什么没有那条记忆」。没有台账时，这个问题只能靠
  猜；有台账时一眼就看到 ``memory:user_profile dropped``。

两个刻意的设计约束：

1. **``build()`` 是同步的纯函数**：同样的输入必得同样的输出（字节级）。压缩是在**调用
   之前**做的（``compress_history``），组装器不碰网络。这样组装结果可缓存、可复现、
   可断言。
2. **输出顺序按输入顺序，不按优先级**。优先级只决定「谁先被丢」，不决定「拼在哪」——
   按优先级拼出来的是 system / 工具 / 记忆 / 历史的乱序，模型读不懂。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import IntEnum
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    runtime_checkable,
)

from ..kernel.errors import ApexPilotError
from .compress import message_text
from .message import Message, Role
from .prompt import render as render_template

__all__ = (
    "AssembledContext",
    "ContextAssembler",
    "ContextBudget",
    "ContextOverflowError",
    "DictTemplateSource",
    "HeuristicCounter",
    "Layer",
    "LayerTrace",
    "Priority",
    "PromptLibrary",
    "TemplateNotFoundError",
    "TemplateSource",
    "TemplateSourceError",
    "MESSAGE_OVERHEAD",
    "MESSAGE_OVERHEAD_DOC",
    "TokenCounter",
    "count_message",
    "count_tool",
)

#: 每条消息的固定开销（role 标记、分隔符）。
#:
#: 默认值刻意取保守侧（宁可高估）：高估只浪费一点预算，低估会算出「还放得下」
#: 而实际发出去被供应商截断。
MESSAGE_OVERHEAD = 4

#: 供应商文档口径的每条消息开销（OpenAI Chat Completions：``tokens_per_message=3``；
#: 另有末尾回复起始的 3，由各宿主的 ``count_messages`` 自己加）。
#:
#: 两个值同时存在不是口径分叉，而是两种用途：**预算守卫要保守（MESSAGE_OVERHEAD）**、
#: **成本估算与展示要接近真值（本常量）**。具体取哪个由宿主在构造期决定，不要在
#: 调用点用布尔开关切换。
MESSAGE_OVERHEAD_DOC = 3


class ContextOverflowError(ApexPilotError):
    """硬约束段自己就超了预算。

    这是**配置问题**，不是运行时问题：系统提示写太长、或预算设太小。继续跑只会让
    每一次调用都被供应商拒掉，所以在这里就失败并说清是哪个段超了多少。
    """

    code = "context_overflow"

    def __init__(self, message: str) -> None:
        super().__init__(message)


class TemplateNotFoundError(ApexPilotError):
    """模板库里没有这个 id（或内容是空串）。

    绝不返回空模板：空系统提示会表现为"模型突然不听指令"，而不是"模板没配对"。
    """

    code = "template_not_found"


class TemplateSourceError(ApexPilotError):
    """模板源本身不可用（数据库连不上、权限不足）。

    与"没这个模板"分开：前者该重试或告警，后者该查 id 拼写。
    """

    code = "template_source_unavailable"


class Priority(IntEnum):
    """越高越**不**可丢。数值小的先被保住。"""

    #: 不可丢：系统提示、当前用户输入。超预算直接报错。
    P0 = 0
    #: 工具定义：先裁数量，再考虑动别的。
    P1 = 1
    #: 召回类（记忆 / 知识）：整条丢，不切半句。
    P2 = 2
    #: 历史对话：先压缩，再按时间丢最旧的。
    P3 = 3


@runtime_checkable
class TokenCounter(Protocol):
    """token 计数。宿主可换成精确分词器（tiktoken / 供应商的 count API）。"""

    def count(self, text: str) -> int: ...


class HeuristicCounter:
    """保守估算：CJK 一字≈1 token，其余 4 字符≈1 token。

    为什么**高估**而不是低估：低估会算出"还放得下"，实际发出去被供应商截断或报错，
    而错误发生在最远的那个环节。高估只浪费一点预算。
    """

    __slots__ = ()

    def count(self, text: str) -> int:
        if not text:
            return 0
        cjk = 0
        for char in text:
            # 汉字 + 全角标点：中日韩文本按字计
            if "\u3000" <= char <= "\u9fff" or "\uff00" <= char <= "\uffef":
                cjk += 1
        rest = len(text) - cjk
        return cjk + (rest + 3) // 4


def count_message(
    message: Message, counter: TokenCounter, *, overhead: int = MESSAGE_OVERHEAD
) -> int:
    """一条消息的 token 数。工具调用已包含在 ``message_text`` 里，不重复加。

    ``overhead`` 默认用保守值 :data:`MESSAGE_OVERHEAD`；要按供应商文档口径（OpenAI
    ``tokens_per_message=3``）计的宿主显式传值。
    """
    if overhead < 0:
        raise ValueError(f"overhead 不能为负，当前为 {overhead!r}")
    return overhead + counter.count(message_text(message))


def count_tool(tool: Any, counter: TokenCounter) -> int:
    """一个工具定义（schema）的 token 数。

    统一按 JSON 估算：工具定义的结构千差万别（dict / dataclass / pydantic），
    逐个适配没有意义——它们最终都得以 JSON schema 发给模型。
    """
    try:
        payload = json.dumps(tool, ensure_ascii=False, default=str, sort_keys=True)
    except (TypeError, ValueError):
        payload = str(tool)
    return counter.count(payload)


@dataclass(frozen=True)
class ContextBudget:
    """一次调用的预算。

    ``reserve_output`` 不是可选项的装饰：把输入塞到刚好满额，模型的输出会被截断在
    半句话上——这比直接报错更难查（看起来"答完了"）。
    """

    max_tokens: int
    reserve_output: int = 0

    def __post_init__(self) -> None:
        if self.max_tokens < 1:
            raise ValueError(f"max_tokens 必须为正，当前 {self.max_tokens}")
        if self.reserve_output < 0:
            raise ValueError(f"reserve_output 不能为负，当前 {self.reserve_output}")
        if self.reserve_output >= self.max_tokens:
            raise ValueError(
                f"reserve_output({self.reserve_output}) 必须小于 max_tokens({self.max_tokens})："
                "否则留给输入的预算为 0"
            )

    @property
    def available(self) -> int:
        return self.max_tokens - self.reserve_output


@dataclass(frozen=True)
class Layer:
    """一段待组装的上下文。一个 ``Layer`` 是「整条丢」的最小单位。

    ``score`` 只对 :attr:`Priority.P2` 有意义：分数低的先丢。同一层里要保持顺序的
    （比如历史），用 ``score`` 升序表达不了——那类请拆成多个 Layer 或直接用 ``Priority.P3``。
    """

    name: str
    priority: Priority
    messages: Tuple[Message, ...] = ()
    tools: Tuple[Any, ...] = ()
    score: float = 0.0

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("Layer.name 不能为空：台账要按名字说清丢了什么")
        object.__setattr__(self, "messages", tuple(self.messages))
        object.__setattr__(self, "tools", tuple(self.tools))
        if self.messages and self.tools:
            raise ValueError(
                f"层 {self.name!r} 同时带 messages 与 tools：两者裁剪单位不同，混在一层说不清"
            )


@dataclass(frozen=True)
class LayerTrace:
    """一层的处置结果。这是"为什么没有那条记忆"的唯一答案来源。"""

    name: str
    priority: Priority
    tokens: int
    kept: bool
    action: str
    note: str = ""

    @property
    def label(self) -> str:
        return f"{self.name}[{self.priority.name}] {self.action} {self.tokens}tok"


@dataclass(frozen=True)
class AssembledContext:
    """组装结果。``messages`` 已按**语义顺序**排好，可直接发给模型。"""

    messages: Tuple[Message, ...]
    tools: Tuple[Any, ...]
    tokens: int
    budget: int
    traces: Tuple[LayerTrace, ...]
    notes: Tuple[str, ...] = field(default_factory=tuple)

    @property
    def dropped(self) -> Tuple[str, ...]:
        """被丢弃或被裁的层名。"""
        return tuple(trace.name for trace in self.traces if trace.action != "kept")

    @property
    def over_budget(self) -> bool:
        return self.tokens > self.budget

    def explain(self) -> str:
        """给人看的一行行台账。"""
        head = (
            f"{self.tokens}/{self.budget} tok，"
            f"{len(self.messages)} 条消息，{len(self.tools)} 个工具"
        )
        lines = [head]
        for trace in self.traces:
            suffix = f"  ({trace.note})" if trace.note else ""
            lines.append(f"  {trace.label}{suffix}")
        for note in self.notes:
            lines.append(f"  ! {note}")
        return "\n".join(lines)


class ContextAssembler:
    """按预算与优先级组装上下文。

    裁剪顺序是写死的，不提供"自定义顺序"的开关——顺序是语义的一部分，可配置只会
    变成"每个项目一套，出事没人说得清"。
    """

    __slots__ = ("_budget", "_counter", "_tool_rank")

    def __init__(
        self,
        budget: ContextBudget,
        *,
        counter: Optional[TokenCounter] = None,
        tool_rank: Optional[Callable[[Any], float]] = None,
    ) -> None:
        self._budget = budget
        self._counter = counter or HeuristicCounter()
        #: 工具保留顺序。默认「越靠前越重要」——SDK 不知道真实调用频率，
        #: 宿主有数据就传进来（例如近 24h 调用次数）。
        self._tool_rank = tool_rank or (lambda _tool: 0.0)

    @property
    def budget(self) -> ContextBudget:
        return self._budget

    def build(self, layers: Sequence[Layer]) -> AssembledContext:
        """按优先级分配预算，再按输入顺序输出。

        分配与输出分成两轮是必须的：分配时要按优先级来（召回层内部还要按分数），
        而输出必须按语义顺序——把两者合成一轮，就得在就地改写消息序列，
        那是"顺序"和"取舍"两件事互相污染。
        """
        items = tuple(layers)
        available = self._budget.available
        traces: Dict[int, LayerTrace] = {}
        chosen_messages: Dict[int, Tuple[Message, ...]] = {}
        chosen_tools: Dict[int, Tuple[Any, ...]] = {}
        notes: List[str] = []

        # ---- 硬约束层先算，算完再谈"还剩多少能花"。
        p0_tokens = 0
        for index, layer in enumerate(items):
            if layer.priority is not Priority.P0:
                continue
            tokens = self._layer_tokens(layer)
            p0_tokens += tokens
            chosen_messages[index] = layer.messages
            chosen_tools[index] = layer.tools
            traces[index] = LayerTrace(layer.name, layer.priority, tokens, True, "kept")
        if p0_tokens > available:
            names = "、".join(layer.name for layer in items if layer.priority is Priority.P0)
            raise ContextOverflowError(
                f"不可丢的段（{names}）需要 {p0_tokens} tok，可用预算只有 {available} tok。"
                "这是配置问题：要么调大 max_tokens，要么缩短系统提示 / 用户输入。"
            )
        remaining = available - p0_tokens

        # ---- 工具层按 rank 从高到低保留，裁掉的是"最不常用"的那几个。
        for index, layer in enumerate(items):
            if layer.priority is not Priority.P1 or (not layer.tools and not layer.messages):
                continue
            if layer.tools:
                kept, used, dropped = self._fit_tools(layer.tools, remaining)
                remaining -= used
                chosen_tools[index] = tuple(kept)
                traces[index] = LayerTrace(
                    layer.name,
                    layer.priority,
                    used,
                    bool(kept),
                    "kept" if not dropped else "trimmed",
                    f"裁掉 {dropped} 个工具（按调用频率从低到高）" if dropped else "",
                )
                if dropped:
                    notes.append(f"{layer.name}：工具从 {len(layer.tools)} 裁到 {len(kept)}")
                continue
            keep, used = self._fit_history(layer.messages, remaining)
            remaining -= used
            chosen_messages[index] = layer.messages[len(layer.messages) - keep :] if keep else ()
            dropped = len(layer.messages) - keep
            traces[index] = LayerTrace(
                layer.name,
                layer.priority,
                used,
                keep > 0,
                "kept" if not dropped else "trimmed",
                f"丢掉最旧 {dropped} 条" if dropped else "",
            )

        # ---- 召回层整条丢，不切半句——半句上下文比没有更糟。
        p2_order = sorted(
            (
                (index, layer)
                for index, layer in enumerate(items)
                if layer.priority is Priority.P2 and (layer.messages or layer.tools)
            ),
            # 稳定排序：分数相同时保持输入顺序，否则"同分丢哪条"取决于实现细节
            key=lambda pair: -pair[1].score,
        )
        for index, layer in p2_order:
            tokens = self._layer_tokens(layer)
            if tokens <= remaining:
                remaining -= tokens
                chosen_messages[index] = layer.messages
                chosen_tools[index] = layer.tools
                traces[index] = LayerTrace(layer.name, layer.priority, tokens, True, "kept")
            else:
                traces[index] = LayerTrace(
                    layer.name,
                    layer.priority,
                    tokens,
                    False,
                    "dropped",
                    "整条丢弃（不做半句裁剪）",
                )

        # ---- 历史层从最新往最旧装，装不下的停。
        for index, layer in enumerate(items):
            if layer.priority is not Priority.P3 or not layer.messages:
                continue
            keep, used = self._fit_history(layer.messages, remaining)
            remaining -= used
            chosen_messages[index] = layer.messages[len(layer.messages) - keep :] if keep else ()
            dropped = len(layer.messages) - keep
            traces[index] = LayerTrace(
                layer.name,
                layer.priority,
                used,
                keep > 0,
                "kept" if not dropped else "trimmed",
                f"丢掉最旧 {dropped} 条" if dropped else "",
            )
            if dropped:
                notes.append(f"{layer.name}：保留最近 {keep}/{len(layer.messages)} 条")

        # ---- 输出：按**输入顺序**，不按优先级。
        messages: List[Message] = []
        tools: List[Any] = []
        total = 0
        for index in range(len(items)):
            for message in chosen_messages.get(index, ()):
                messages.append(message)
                total += count_message(message, self._counter)
            for tool in chosen_tools.get(index, ()):
                tools.append(tool)
                total += count_tool(tool, self._counter)

        # 最后防线：预算算错是这里自己的 bug，绝不能静默发出去
        if total > available:
            raise ContextOverflowError(
                f"组装结果 {total} tok 超过可用预算 {available} tok——这是组装器自身的缺陷，"
                "请带上这一轮的 Layer 配置报 issue"
            )

        return AssembledContext(
            messages=tuple(messages),
            tools=tuple(tools),
            tokens=total,
            budget=self._budget.max_tokens,
            traces=tuple(traces[index] for index in sorted(traces)),
            notes=tuple(notes),
        )

    # ------------------------------------------------------------------ 内部
    def _layer_tokens(self, layer: Layer) -> int:
        if layer.tools:
            return sum(count_tool(tool, self._counter) for tool in layer.tools)
        return sum(count_message(message, self._counter) for message in layer.messages)

    def _fit_tools(self, tools: Sequence[Any], remaining: int) -> Tuple[List[Any], int, int]:
        """按 rank 从高到低贪心保留，返回 ``(保留的, 用量, 裁掉个数)``。

        输出顺序保持**原顺序**：工具列表的顺序会被模型用来推断偏好，按 rank 重排
        等于偷偷改了行为。
        """
        ranked = sorted(range(len(tools)), key=lambda i: (-self._tool_rank(tools[i]), i))
        chosen: set[int] = set()
        used = 0
        for i in ranked:
            cost = count_tool(tools[i], self._counter)
            if used + cost <= remaining:
                chosen.add(i)
                used += cost
        kept = [tools[i] for i in range(len(tools)) if i in chosen]
        return kept, used, len(tools) - len(kept)

    def _fit_history(self, messages: Sequence[Message], remaining: int) -> Tuple[int, int]:
        """从最新往最旧装，返回 ``(保留条数, 用量)``。

        截断点落在 ``tool`` 消息上时会继续往前丢：留下没有对应 ``tool_call`` 的工具
        结果，多数供应商会直接 400；就算不报错，模型也会拿它当"用户说的"来用。
        """
        used = 0
        count = 0
        for message in reversed(messages):
            cost = count_message(message, self._counter)
            if used + cost > remaining:
                break
            used += cost
            count += 1
        while count and messages[len(messages) - count].role is Role.TOOL:
            used -= count_message(messages[len(messages) - count], self._counter)
            count -= 1
        return count, used


@runtime_checkable
class TemplateSource(Protocol):
    """模板库的读取口。版本、A/B、审核流程都属于内容资产，留在宿主。

    ``get`` 找不到时返回 ``None``（而不是抛异常）——"没有这个 id"是正常返回值，
    "数据库连不上"才是异常。两者混在一个错误码里，调用方没法决定是重试还是改 id。
    """

    def get(self, template_id: str) -> Optional[str]: ...


class DictTemplateSource:
    """进程内模板源。测试与小项目够用；生产接 DB / CMS 实现同一协议。"""

    __slots__ = ("_templates",)

    def __init__(self, templates: Mapping[str, str]) -> None:
        self._templates = dict(templates)

    def get(self, template_id: str) -> Optional[str]:
        return self._templates.get(template_id)

    def ids(self) -> Tuple[str, ...]:
        return tuple(sorted(self._templates))


class PromptLibrary:
    """模板的 SDK 侧：取 → 校验 → 渲染。不碰版本与审核。"""

    __slots__ = ("_source",)

    def __init__(self, source: TemplateSource) -> None:
        if not callable(getattr(source, "get", None)):
            raise TypeError("TemplateSource 必须实现 get(template_id) -> str | None")
        self._source = source

    def get(self, template_id: str) -> str:
        try:
            raw = self._source.get(template_id)
        except Exception as exc:  # noqa: BLE001 - 源的各种失败统一成"源不可用"
            raise TemplateSourceError(
                f"读取模板 {template_id!r} 失败：{type(exc).__name__}: {exc}"
            ) from exc
        if raw is None:
            raise TemplateNotFoundError(f"模板库里没有 {template_id!r}（检查 id 拼写）")
        if not raw.strip():
            raise TemplateNotFoundError(
                f"模板 {template_id!r} 内容是空的：空系统提示会表现成「模型不听指令」"
            )
        return raw

    def render(self, template_id: str, **variables: Any) -> str:
        return render_template(self.get(template_id), **variables)

    def system(self, template_id: str, **variables: Any) -> Message:
        return Message.system(self.render(template_id, **variables), name=template_id)
