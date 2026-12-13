"""单 agent：定义 + 一次会话的 ReAct 循环。

职责范围收在「一个 agent 能独立跑完一轮对话」：

- **做**：系统提示、工具集、模型调用、工具执行与结果回填、停止条件与预算、历史窗口；
- **不做**：图节点调度、并发分支、``interrupt`` 挂起恢复、状态持久化——那些属于
  图与执行器。这里把单 agent 的语义跑顺，执行器才有可编排的单元。

三条取舍写死在这里，因为它们决定了故障长什么样：

1. **超预算抛异常而不是返回已有结果**——静默截断会让上层以为任务完成（拿到的可能
   只是「我这就去查」），把「没收敛」这个事实藏起来。
2. **工具失败不中断循环**——在 ReAct 里「缺参数 / 无权限 / 目标不存在」是正常信息，
   回填给模型它就能自我纠正；中断等于把可自愈的失败变成整轮失败。
3. **默认串行执行工具**——多个调用的先后是否重要，从调用本身看不出来（「先写后读」
   与「同时查两个城市」长得一样），并发会在前一种情况下制造难复现的竞态。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, AsyncIterator, Callable, Iterable, Mapping, Optional, Sequence

from .compress import SummaryCache, compress_history
from .memory import trim_history
from .message import Message, Role, ToolCall
from .model import ModelCapabilityError, ModelProvider, Usage
from .prompt import system_message
from .sandbox import Sandbox, SandboxError
from .tool import ToolResult, ToolSpec

__all__ = (
    "AgentLimits",
    "MemoryPolicy",
    "EventType",
    "AgentEvent",
    "AgentResult",
    "Agent",
    "AgentError",
    "AgentInputError",
    "AgentBudgetExceededError",
    "AGENT_NODE_TYPE",
    "AGENT_NODE_VERSIONS",
    "agent_node",
    "register_agent_node",
    "AgentGraph",
    "FanOutGraph",
    "interrupt",
)


# -------------------------------------------------------------------------- 异常
class AgentError(Exception):
    """agent 层错误基类。

    继承 ``Exception`` 而非 ``ValueError``：这些是运行时语义错误（没收敛、输入与角色
    设定冲突），不是参数类型错误。
    """


class AgentInputError(AgentError, ValueError):
    """输入不满足 agent 的约定（空消息、自带 system 消息等）。"""


class AgentBudgetExceededError(AgentError):
    """循环轮数超过 ``max_steps`` 仍未收敛。"""


# ------------------------------------------------------------------------ 定义
@dataclass(frozen=True)
class AgentLimits:
    """一次运行的上限。"""

    #: 最多问几次模型（每轮可能包含多个工具调用）。
    max_steps: int = 10
    #: 同一轮内同时执行几个工具；1 表示串行。
    max_parallel_tools: int = 1


@dataclass(frozen=True)
class MemoryPolicy:
    """历史窗口策略：硬截断 + 可选的摘要压缩。

    截断和压缩是两件事，都得有：截断是**最后防线**（保证不超窗口），压缩是**减少损失**
    （把早期对话压成一条摘要而不是直接丢）。只截断不压缩的代价不报错，只表现为
    「模型突然不遵守一开始的约束」。
    """

    #: 进入模型的历史条数上限；``None`` 表示不截断。
    max_history_messages: Optional[int] = None
    #: 是否把超窗口的早期对话压成摘要。**默认关**：要多花一次模型调用，属成本决策。
    summarize: bool = False
    #: 超过这么多条才压。
    summarize_threshold: int = 20
    #: 最近这么多条保留原文。摘要是有损的，而最近轮次对当前轮最关键。
    summarize_keep_recent: int = 6
    #: 单次摘要调用的上限（秒）。超时即降级为截断，不阻塞对话。
    summarize_timeout: float = 20.0


class EventType(StrEnum):
    """事件类型。给试验台展示、日志与审计、上层进度提示共用。"""

    MODEL_START = "model_start"
    TEXT_DELTA = "text_delta"
    #: 思考过程中的增量。不并入 TEXT_DELTA：前端要把「思考」和「回答」分开展示，
    #: 混在一起就没法折叠
    REASONING_DELTA = "reasoning_delta"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    STEP_END = "step_end"
    FINAL = "final"


@dataclass(frozen=True)
class AgentEvent:
    """一次运行中的可观察事实。

    ``message`` 只出现在 ``FINAL`` 上（最终答复需要有完整结构，不能只有文本）；
    ``usage`` 只出现在 ``STEP_END`` 上（按轮计量，便于定位哪一轮特别贵）。
    """

    type: EventType
    step: int
    text: str = ""
    tool_call: Optional[ToolCall] = None
    tool_result: Optional[ToolResult] = None
    message: Optional[Message] = None
    usage: Optional[Usage] = None
    error: Optional[str] = None


@dataclass(frozen=True)
class AgentResult:
    """一次运行的完整结果。"""

    message: Message
    steps: int
    usage: Usage
    tool_results: tuple[ToolResult, ...] = ()
    events: tuple[AgentEvent, ...] = ()

    def __post_init__(self) -> None:
        if self.message.role is not Role.ASSISTANT:
            raise AgentError(f"最终消息必须是 assistant，当前 role={self.message.role.value}")


def _text_of(value: Any) -> str:
    """把工具返回值变成模型好读的文本。

    字符串原样返回；其余序列化成 JSON 而不是用 ``str()``——``str({'a': 1})`` 是 Python
    的 repr（单引号、可能含 ``None``），模型对合法 JSON 的解析要稳得多。
    """
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def _trim(history: list[Message], limit: Optional[int]) -> tuple[Message, ...]:
    """按窗口截断历史（规则见 :mod:`apexpilot.agentkit.memory`）。

    实现已下沉到 ``memory`` 子包：截断规则与「绝不留下孤立 tool 消息」这条约束
    是对话记忆的核心语义，不该只活在 Agent 的私有函数里。
    """
    return trim_history(history, limit)


# ------------------------------------------------------------------------ 主体
@dataclass(frozen=True)
class Agent:
    """一个单 agent：角色设定 + 模型 + 工具集 + 预算 + 记忆窗口。"""

    name: str
    instructions: str
    model: ModelProvider
    tools: tuple[ToolSpec, ...] = ()
    limits: AgentLimits = field(default_factory=AgentLimits)
    memory: MemoryPolicy = field(default_factory=MemoryPolicy)
    #: 工具执行器。``None``（默认）= 旧行为：直接在进程内调 ``spec.ainvoke``。
    #: 要隔离就显式注入 ``InProcessSandbox`` / ``SubprocessSandbox`` / 宿主实现。
    sandbox: Optional[Sandbox] = None
    # 索引由构造期算好：模型回传的是扁平名，运行时不该再遍历工具列表
    #: 摘要缓存。按「被压掉那段的指纹」命中，避免长对话每轮都花一次模型调用。
    _summary_cache: SummaryCache = field(default_factory=SummaryCache, repr=False, compare=False)
    _by_flat: Mapping[str, ToolSpec] = field(default_factory=dict, repr=False, compare=False)
    _by_id: Mapping[str, ToolSpec] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "tools", tuple(self.tools))

        if not isinstance(self.name, str) or not self.name.strip():
            raise AgentError("agent 的 name 必须是非空字符串")
        if not isinstance(self.instructions, str) or not self.instructions.strip():
            raise AgentError(
                f"agent {self.name!r} 的 instructions 必须是非空字符串；"
                "空系统提示等于没有角色设定，通常是想漏了"
            )
        if self.limits.max_steps < 1:
            raise AgentError(f"max_steps 至少为 1，当前 {self.limits.max_steps}")
        if self.limits.max_parallel_tools < 1:
            raise AgentError(f"max_parallel_tools 至少为 1，当前 {self.limits.max_parallel_tools}")
        if self.memory.max_history_messages is not None and self.memory.max_history_messages < 1:
            raise AgentError(
                f"max_history_messages 必须是正整数或 None，当前 {self.memory.max_history_messages}"
            )
        if self.memory.summarize_threshold < 2:
            raise AgentError(
                f"summarize_threshold 至少为 2，当前 {self.memory.summarize_threshold}；"
                "小于 2 等于每轮都压，而每次都至少要保留一轮原文"
            )
        if self.memory.summarize_keep_recent < 1:
            raise AgentError(
                f"summarize_keep_recent 至少为 1，当前 {self.memory.summarize_keep_recent}"
            )
        if self.memory.summarize_keep_recent >= self.memory.summarize_threshold:
            raise AgentError(
                f"summarize_keep_recent({self.memory.summarize_keep_recent}) 必须小于 "
                f"summarize_threshold({self.memory.summarize_threshold})，否则永远不会触发压缩"
            )
        if self.memory.summarize_timeout <= 0:
            raise AgentError(
                f"summarize_timeout 必须为正数，当前 {self.memory.summarize_timeout}"
            )

        by_id: dict[str, ToolSpec] = {}
        by_flat: dict[str, ToolSpec] = {}
        for spec in self.tools:
            if spec.id in by_id:
                raise AgentError(f"agent {self.name!r} 的工具 id {spec.id!r} 重复")
            if spec.name in by_flat:
                raise AgentError(
                    f"agent {self.name!r} 里工具 {by_flat[spec.name].id!r} 与 {spec.id!r} "
                    f"压成模型函数名后都是 {spec.name!r}，会导致调错工具"
                )
            by_id[spec.id] = spec
            by_flat[spec.name] = spec

        object.__setattr__(self, "_by_id", MappingProxyType(by_id))
        object.__setattr__(self, "_by_flat", MappingProxyType(by_flat))

    # ------------------------------------------------------------------ 对外
    def tool_schemas(self) -> list[dict[str, Any]]:
        """给模型的工具描述列表。"""
        return [spec.schema() for spec in self.tools]

    async def astream(self, messages: Iterable[Any], **options: Any) -> AsyncIterator[AgentEvent]:
        """跑一轮会话，逐个产出事件。

        事件如实反映发生的事：工具失败也会产 ``TOOL_RESULT``；异常时不产 ``FINAL``
        ——先给一个「完成」再报错会让上层误判。

        **这里才查 ``supports_streaming``**：Agent 是 SDK 里唯一对调用方承诺「流式输出」
        的地方。检查不放在 ``BaseModelProvider.astream``，因为回放用的 ``TapeProvider``
        覆写了那个方法、自带一份 ``_check_capabilities``，塞进被覆写的方法里会让回放
        路径绕过它——两条路径守住同一件事，只能守住其中一条。
        """
        if not self.model.capabilities.supports_streaming:
            raise ModelCapabilityError(
                f"模型 {self.model.model_id} 未声明支持流式（supports_streaming=False）；"
                "改用 run()（非流式聚合，不向调用方承诺流式输出），"
                "或在适配器里如实覆写 capabilities"
            )
        async for event in self._drive(messages, **options):
            yield event

    async def _drive(
        self, messages: Iterable[Any], **options: Any
    ) -> AsyncIterator[AgentEvent]:
        """真正的循环主体。``run`` 直接用它——非流式调用不该被流式能力拦住。

        参数化「流式与否」而不是复制一份循环：两份循环迟早会分叉，而
        「流式与非流式结果不同」是本项目明令避免的那类问题。
        """
        history = list(self._normalize_input(messages))
        schemas = self.tool_schemas()

        for step in range(1, self.limits.max_steps + 1):
            yield AgentEvent(type=EventType.MODEL_START, step=step)

            texts: list[str] = []
            reasonings: list[str] = []
            calls: list[ToolCall] = []
            step_usage = Usage()

            async for chunk in self.model.astream(
                [self._system_message(), *await self._prepare_history(history)],
                tools=schemas,
                **options,
            ):
                if chunk.delta_text:
                    texts.append(chunk.delta_text)
                    yield AgentEvent(type=EventType.TEXT_DELTA, step=step, text=chunk.delta_text)
                if chunk.delta_reasoning:
                    reasonings.append(chunk.delta_reasoning)
                    yield AgentEvent(
                        type=EventType.REASONING_DELTA, step=step, text=chunk.delta_reasoning
                    )
                if chunk.delta_tool_calls:
                    calls.extend(chunk.delta_tool_calls)
                if chunk.usage is not None:
                    step_usage = chunk.usage

            # 思考内容必须随这条 assistant 消息进历史：下一轮要原样回传给供应商，
            # 不存就等于把已经拿到的思考内容扔了，思考模式下下一轮直接 400
            _reasoning = "".join(reasonings)
            assistant = Message.assistant(
                "".join(texts) or None,
                tool_calls=calls,
                meta={"reasoning_content": _reasoning} if _reasoning else {},
            )

            if not calls:
                # FINAL 也要带本轮用量：最后一轮直接结束，不会再有 STEP_END，
                # 而长文本通常产生在这一轮，丢了它会让计量系统性偏低
                yield AgentEvent(
                    type=EventType.FINAL, step=step, message=assistant, usage=step_usage
                )
                return

            for call in calls:
                yield AgentEvent(type=EventType.TOOL_CALL, step=step, tool_call=call)

            results = await self._execute_tools(calls)
            for call, result in zip(calls, results):
                yield AgentEvent(
                    type=EventType.TOOL_RESULT, step=step, tool_call=call, tool_result=result
                )

            history.append(assistant)
            history.extend(
                Message.tool_result(result.tool_call_id or call.id, _text_of_result(result))
                for call, result in zip(calls, results)
            )

            yield AgentEvent(type=EventType.STEP_END, step=step, usage=step_usage)

        raise AgentBudgetExceededError(
            f"agent {self.name!r} 在 {self.limits.max_steps} 轮内未收敛；"
            "可能是模型反复调用工具或工具始终失败，请检查轨迹后调整预算或工具"
        )

    async def run(self, messages: Iterable[Any], **options: Any) -> AgentResult:
        """非流式入口：消费 ``_drive`` 聚合成完整结果。

        与手动消费 ``astream`` 得到的最终消息一致——和「流式与非流式只维护一套」
        是同一条原则。走 ``_drive`` 而不是 ``astream``：后者要求模型支持流式，
        而这里本来就不向谁承诺流式输出（模型只提供非流式接口时，run 该能用）。
        """
        events: list[AgentEvent] = []
        final: Optional[Message] = None
        steps = 0
        usage = Usage()
        tool_results: list[ToolResult] = []

        async for event in self._drive(messages, **options):
            events.append(event)
            steps = max(steps, event.step)
            if event.type is EventType.STEP_END and event.usage is not None:
                usage = Usage(
                    input_tokens=usage.input_tokens + event.usage.input_tokens,
                    output_tokens=usage.output_tokens + event.usage.output_tokens,
                )
            elif event.type is EventType.FINAL and event.usage is not None:
                usage = Usage(
                    input_tokens=usage.input_tokens + event.usage.input_tokens,
                    output_tokens=usage.output_tokens + event.usage.output_tokens,
                )
            if event.type is EventType.TOOL_RESULT and event.tool_result is not None:
                tool_results.append(event.tool_result)
            if event.type is EventType.FINAL:
                final = event.message

        if final is None:  # 生成器已结束却又没有 FINAL，说明实现有缺口
            raise AgentError(f"agent {self.name!r} 的流结束但没有 FINAL 事件")
        return AgentResult(
            message=final,
            steps=steps,
            usage=usage,
            tool_results=tuple(tool_results),
            events=tuple(events),
        )

    # ------------------------------------------------------------------ 内部
    async def _prepare_history(self, history: Sequence[Message]) -> tuple[Message, ...]:
        """组装发给模型的历史：先压缩（减少损失），再硬截断（最后防线）。

        顺序不能反：先截断的话早段已经丢了，压缩就没东西可压。
        """
        messages = tuple(history)
        if self.memory.summarize:
            result = await compress_history(
                messages,
                model=self.model,
                threshold=self.memory.summarize_threshold,
                keep_recent=self.memory.summarize_keep_recent,
                timeout=self.memory.summarize_timeout,
                cache=self._summary_cache,
            )
            messages = result.messages
        return _trim(list(messages), self.memory.max_history_messages)

    def _system_message(self) -> Message:
        return system_message(self.instructions, name=self.name)

    def _normalize_input(self, messages: Iterable[Any]) -> tuple[Message, ...]:
        items: list[Message] = []
        for item in messages:
            if isinstance(item, Message):
                items.append(item)
            elif isinstance(item, Mapping):
                items.append(Message.from_dict(item))
            else:
                raise AgentInputError(
                    f"messages 只能是 Message 或序列化后的映射，当前为 {type(item).__name__}"
                )
        if not items:
            raise AgentInputError("messages 不能为空")
        for message in items:
            if message.role is Role.SYSTEM:
                # instructions 是唯一的系统提示；两条 system 会让不同模型的优先级表现不一致
                raise AgentInputError(
                    f"agent {self.name!r} 自己提供系统提示；传入的 messages 不要含 "
                    "role=system，否则会出现两条系统提示"
                )
        return tuple(items)

    def _resolve(self, name: str) -> Optional[ToolSpec]:
        """先按扁平名（模型通常回传这个）再按工具 id 解析。"""
        spec = self._by_flat.get(name)
        if spec is not None:
            return spec
        return self._by_id.get(name)

    async def _execute_tools(self, calls: list[ToolCall]) -> list[ToolResult]:
        """执行一轮里的全部工具调用。

        并发时结果顺序仍与调用顺序一致——否则同一份对话在两次运行里会产生不同的
        历史，模型行为随之漂移。
        """
        limit = self.limits.max_parallel_tools
        if limit == 1 or len(calls) <= 1:
            return [await self._run_one(call) for call in calls]

        results: list[ToolResult] = []
        for start in range(0, len(calls), limit):
            batch = calls[start : start + limit]
            results.extend(await asyncio.gather(*(self._run_one(call) for call in batch)))
        return results

    async def _run_one(self, call: ToolCall) -> ToolResult:
        spec = self._resolve(call.name)
        if spec is None:
            # 名字写错是可自愈的错误：回填给模型，它通常会改用正确名字
            available = "、".join(sorted(self._by_flat)) or "（无）"
            return ToolResult(
                ok=False,
                error=f"工具 {call.name!r} 不存在（可用工具：{available}）",
                arguments=dict(call.arguments),
                tool_call_id=call.id,
            )
        if self.sandbox is not None:
            # 沙箱拒绝（不可跨进程、限额配置错）也是「这次调用没成」，不该让整条
            # 执行链崩掉：回填给模型，它通常能换个工具或换个参数重试。
            try:
                return await self.sandbox.execute(
                    spec, call.arguments, tool_call_id=call.id
                )
            except SandboxError as exc:
                return ToolResult(
                    ok=False,
                    error=f"沙箱拒绝执行：{exc}",
                    arguments=dict(call.arguments),
                    tool_call_id=call.id,
                )
        return await spec.ainvoke(call.arguments, tool_call_id=call.id)


def _text_of_result(result: ToolResult) -> str:
    """工具结果回填成文本：成功给序列化后的值，失败给错误。"""
    if result.ok:
        return _text_of(result.value)
    return f"工具执行失败：{result.error}"


# ------------------------------------------------------------------ 图编排
#: ``agent_node`` 注册到 ``NodeRegistry`` 时使用的节点类型。
AGENT_NODE_TYPE = "agent.react"

#: 该节点类型的 config 版本列表（显式列举，见 ``kernel.module.NodeDecl``）。
AGENT_NODE_VERSIONS = (1,)


def agent_node(
    agent: "Agent",
    *,
    state_key: str = "messages",
    on_result: Optional[Callable[["AgentResult"], None]] = None,
) -> Callable[[Mapping[str, Any], Mapping[str, Any]], Any]:
    """把一次完整的 ReAct 循环包成 ``agentkit.engine`` 可编排的节点。

    分工：「什么时候跑 agent、跑完去哪」由引擎的图决定；「一轮对话怎么跑完」由
    ``Agent`` 决定。两者分开，单 agent 才能和 plan / 人工确认 / 反思这些节点拼进
    同一张图——那些节点在 ``Agent`` 的「不做」清单里（见模块 docstring）。

    节点从 ``state[state_key]`` 读历史，跑完把「原历史 + 最终 assistant 消息」写回
    同一键。中间的工具调用与用量通过 ``on_result`` 交给装配方，**不塞进 state**：
    图状态要能进检查点，必须保持可 JSON 序列化。

    :param agent: 要执行的 agent。
    :param state_key: 读写对话历史的 state 键。
    :param on_result: 可选回调；拿到完整 ``AgentResult``（含 steps / usage /
        tool_results / events），用于埋点或审计，不影响图状态。
    """

    async def _node(
        node_config: Mapping[str, Any], state: Mapping[str, Any]
    ) -> dict[str, Any]:
        history = tuple(state.get(state_key) or ())
        result = await agent.run(history)
        if on_result is not None:
            on_result(result)
        return {state_key: [*history, result.message]}

    _node.__name__ = f"agent_node[{agent.name}]"
    return _node


def register_agent_node(
    registry: Any,
    agent: "Agent",
    *,
    node_type: str = AGENT_NODE_TYPE,
    state_key: str = "messages",
    on_result: Optional[Callable[["AgentResult"], None]] = None,
) -> None:
    """把 :func:`agent_node` 注册进 ``NodeRegistry``（同时声明类型与版本）。

    等价于直接 ``registry.register(NodeDecl(...), fn)``，只是把「类型 + 版本」这对
    必然一起出现的东西收在一处，装配方不必自己记版本号。
    """
    from ..kernel.module import NodeDecl
    from .engine.registry import NodeRegistry

    if not isinstance(registry, NodeRegistry):
        raise TypeError(
            f"registry 必须是 NodeRegistry，当前为 {type(registry).__name__}"
        )
    registry.register(
        NodeDecl(type=node_type, versions=AGENT_NODE_VERSIONS),
        agent_node(agent, state_key=state_key, on_result=on_result),
    )


# ------------------------------------------------------------------ 图编排装配
def interrupt(request: str, payload: Mapping[str, Any] | None = None) -> Any:
    """在节点里主动挂起，等外部审批 / 补参数后由引擎恢复。

    返回的是 ``agentkit.engine.NodeInterrupt``；恢复时**该节点会从头再跑一遍**，
    所以副作用要放在 ``raise`` 之后，或用幂等键包住（这是范式约束，不是实现缺陷）。
    惰性 import 是为了避免 ``agentkit.agent`` 与 ``agentkit.engine`` 在包初始化时互相拖入。
    """
    from .engine.control import NodeInterrupt

    return NodeInterrupt(request, payload)


@dataclass
class AgentGraph:
    """把单个 ``Agent`` 装进一张图：调度、中断、检查点都交给引擎。

    ``Agent`` 自己只负责「一轮对话怎么跑完」；「什么时候跑、跑完去哪、崩了从哪恢复」
    由 ``agentkit.engine`` 负责。装上检查点与中断存储后，这张图就同时具备：

    - **图节点调度**：agent 是图上的一个节点，前后可以接 plan / 审批 / 复盘节点；
    - **interrupt 挂起恢复**：节点 raise ``interrupt(...)`` 后返回 ``interrupted``，
      带 ``approval_id`` 恢复（节点从头重跑）；
    - **状态持久化**：每个节点提交的 state 快照写进检查点，``thread_id`` 维度可恢复。
    """

    agent: "Agent"
    state_key: str = "messages"
    thread_id: str = "default"
    checkpoints: Any = None
    interrupts: Any = None
    max_steps: int = 100
    node_checkpoints: bool = False

    def build(self) -> Any:
        """装配一个 ``AsyncEngine``（同一 ``thread_id`` + 同一对存储即可接着跑）。"""
        from ..kernel import GraphSpec, NodeSpec
        from .engine import AsyncEngine, NodeRegistry, RouterRegistry

        spec = GraphSpec(
            id=f"agent.{self.agent.name}",
            nodes=(NodeSpec(id="agent", type=AGENT_NODE_TYPE),),
            edges=(),
            entry="agent",
        )
        registry = NodeRegistry(app_id=f"agent.{self.agent.name}")
        register_agent_node(registry, self.agent, state_key=self.state_key)
        return AsyncEngine(
            spec,
            registry,
            RouterRegistry(),
            checkpoints=self.checkpoints,
            interrupts=self.interrupts,
            thread_id=self.thread_id,
            max_steps=self.max_steps,
            node_checkpoints=self.node_checkpoints,
        )

    async def run(
        self,
        messages: Iterable[Any],
        *,
        resume: Mapping[str, Any] | None = None,
        on_event: Any = None,
    ) -> Any:
        """跑一轮（或从 ``resume`` 恢复）。返回引擎的 ``RunResult``。"""
        return await self.build().arun(
            {self.state_key: list(messages)},
            resume=resume,
            on_event=on_event,
        )


@dataclass
class FanOutGraph:
    """多个 agent 并行跑一张图（分支数在装配期固定）。

    每个分支有自己的 state 键（``<state_key>.<branch_id>``），互不覆盖；分支用
    ``FanOut`` 静态扇出，由引擎并发执行并在汇合节点等待全部完成。
    """

    agents: tuple["Agent", ...]
    state_key: str = "messages"
    join_id: str = "join"

    def __post_init__(self) -> None:
        object.__setattr__(self, "agents", tuple(self.agents))
        if not self.agents:
            raise AgentError("FanOutGraph 至少需要一个 agent")

    @staticmethod
    def _branch_id(index: int) -> str:
        return f"agent_{index}"

    def _branch_state_key(self, branch_id: str) -> str:
        return f"{self.state_key}.{branch_id}"

    def initial_state(self, messages: Iterable[Any]) -> dict[str, Any]:
        """把同一份输入铺到每个分支的 state 键上。"""
        seed = list(messages)
        return {
            self._branch_state_key(self._branch_id(i)): list(seed)
            for i in range(len(self.agents))
        }

    def branch_messages(self, state: Mapping[str, Any]) -> dict[str, list[Any]]:
        """按分支 id 取回每个分支产出的消息列表。"""
        return {
            self._branch_id(i): list(
                state.get(self._branch_state_key(self._branch_id(i))) or ()
            )
            for i in range(len(self.agents))
        }

    def build(self) -> Any:
        from ..kernel import EdgeSpec, GraphSpec, NodeSpec
        from ..kernel.module import NodeDecl
        from .engine import AsyncEngine, NodeRegistry, RouterRegistry
        from .engine.control import FanOut

        branch_ids = tuple(self._branch_id(i) for i in range(len(self.agents)))
        nodes = (
            NodeSpec(id="start", type="agent.fanout_start"),
            *(
                NodeSpec(id=bid, type=f"{AGENT_NODE_TYPE}.{bid}")
                for bid in branch_ids
            ),
            NodeSpec(id=self.join_id, type="agent.fanout_join"),
        )
        edges = (
            *(EdgeSpec(source="start", target=bid, router=None) for bid in branch_ids),
            *(EdgeSpec(source=bid, target=self.join_id, router=None) for bid in branch_ids),
        )
        spec = GraphSpec(id="agent.fanout", nodes=nodes, edges=edges, entry="start")

        registry = NodeRegistry(app_id="agent.fanout")
        registry.register(
            NodeDecl(type="agent.fanout_start", versions=(1,)),
            lambda cfg, st: FanOut(branch_ids),
        )
        for bid, agent in zip(branch_ids, self.agents):
            register_agent_node(
                registry,
                agent,
                node_type=f"{AGENT_NODE_TYPE}.{bid}",
                state_key=self._branch_state_key(bid),
            )
        registry.register(
            NodeDecl(type="agent.fanout_join", versions=(1,)),
            lambda cfg, st: {},
        )
        return AsyncEngine(spec, registry, RouterRegistry())

    async def run(
        self,
        messages: Iterable[Any],
        *,
        on_event: Any = None,
    ) -> Any:
        return await self.build().arun(self.initial_state(messages), on_event=on_event)
