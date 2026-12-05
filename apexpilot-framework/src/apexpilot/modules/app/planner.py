"""任务分解：planner 拆子任务 → 动态扇出并行 → aggregate 汇总。

这是「C 任务分解」在图形执行器上的落地：**planner 返回 ``SendBatch``**，分支数量
在运行期由模型输出决定，而不是在图上写死。engine 的并行执行、失败策略、
reducer 合并全部直接复用。

一个已知限制：``SendBatch`` 没有 ``update`` 能力，所以拆解出的子任务列表
**不会**进 state。要审计拆解过程只能看模型的原始输出。这是 engine 的控制流
设计决定的（``Send.arg`` 是分支私有的），不在这一层绕过。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ...agentkit.engine import NodeFn, Send, SendBatch
from ...agentkit.message import Message
from .errors import AppError, InvalidNodeConfigError
from .nodes import _run_agent
from .registry import AgentRegistry

__all__ = (
    "AGGREGATE_NODE_TYPE",
    "PLANNER_NODE_TYPE",
    "AggregateNodeConfig",
    "PlannerNodeConfig",
    "make_aggregate_node",
    "make_planner_node",
)

PLANNER_NODE_TYPE = "app.planner"
AGGREGATE_NODE_TYPE = "app.aggregate"

#: 列表标记：``- ``、``* ``、``1. ``、``1、``、``1) ``。只在**标记后跟空白**时才剥，
#: 否则「2024 年的报告」会被削成「年的报告」。
_LIST_MARKER = re.compile(r"^\s*(?:[-*+]|\d+[.、)])\s+")


@dataclass(frozen=True)
class PlannerNodeConfig:
    """``app.planner`` 节点的 config。"""

    agent: str
    """负责拆解的 agent 名。"""

    target: str
    """每个子任务交给哪个节点执行（通常是一个 ``app.agent`` 节点）。"""

    input_key: str = "input"
    task_key: str = "input"
    """写进分支 state 的字段名。**必须与 target 节点的 ``input_key`` 一致**，
    否则 worker 读不到子任务。"""

    max_tasks: int = 8
    instructions: str = ""

    def __post_init__(self) -> None:
        for name in ("agent", "target", "input_key", "task_key"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise InvalidNodeConfigError(f"{name} 必须是非空字符串，当前为 {value!r}")
            object.__setattr__(self, name, value.strip())
        if self.max_tasks < 1:
            raise InvalidNodeConfigError(f"max_tasks 至少为 1，当前 {self.max_tasks}")

    @classmethod
    def from_mapping(cls, raw: Any) -> PlannerNodeConfig:
        if not isinstance(raw, Mapping):
            raise InvalidNodeConfigError(
                f"节点 config 必须是映射（dict），当前为 {type(raw).__name__}"
            )
        for required in ("agent", "target"):
            if required not in raw:
                raise InvalidNodeConfigError(
                    f"app.planner 节点的 config 必须包含 {required} 字段，"
                    f"当前 keys={sorted(raw)}"
                )
        return cls(
            agent=raw["agent"],
            target=raw["target"],
            input_key=raw.get("input_key", "input"),
            task_key=raw.get("task_key", "input"),
            max_tasks=raw.get("max_tasks", 8),
            instructions=raw.get("instructions", "") or "",
        )


@dataclass(frozen=True)
class AggregateNodeConfig:
    """``app.aggregate`` 节点的 config。"""

    agent: str
    input_key: str = "input"
    items_key: str = "results"
    """分支结果经 reducer 合并后的列表所在字段。"""

    output_key: str = "final"
    instructions: str = ""

    def __post_init__(self) -> None:
        for name in ("agent", "input_key", "items_key", "output_key"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise InvalidNodeConfigError(f"{name} 必须是非空字符串，当前为 {value!r}")
            object.__setattr__(self, name, value.strip())

    @classmethod
    def from_mapping(cls, raw: Any) -> AggregateNodeConfig:
        if not isinstance(raw, Mapping):
            raise InvalidNodeConfigError(
                f"节点 config 必须是映射（dict），当前为 {type(raw).__name__}"
            )
        if "agent" not in raw:
            raise InvalidNodeConfigError(
                f"app.aggregate 节点的 config 必须包含 agent 字段，当前 keys={sorted(raw)}"
            )
        return cls(
            agent=raw["agent"],
            input_key=raw.get("input_key", "input"),
            items_key=raw.get("items_key", "results"),
            output_key=raw.get("output_key", "final"),
            instructions=raw.get("instructions", "") or "",
        )


def make_planner_node(registry: AgentRegistry) -> NodeFn:
    """构造 ``app.planner`` 节点的实现。"""

    def node(raw_config: Mapping[str, Any], state: Mapping[str, Any]) -> Any:
        config = PlannerNodeConfig.from_mapping(raw_config)
        agent = registry.resolve(config.agent)

        task = state.get(config.input_key)
        if task is None or str(task).strip() == "":
            raise AppError(
                f"planner {config.agent!r} 的输入字段 {config.input_key!r} 不存在或为空"
            )

        prompt = _build_plan_prompt(config, str(task))
        result = _run_agent(agent, (Message.user(prompt),))
        tasks = _parse_tasks(result.message.text, config)

        return SendBatch(
            sends=tuple(Send(config.target, {config.task_key: item}) for item in tasks)
        )

    return node


def make_aggregate_node(registry: AgentRegistry) -> NodeFn:
    """构造 ``app.aggregate`` 节点的实现。"""

    def node(raw_config: Mapping[str, Any], state: Mapping[str, Any]) -> Mapping[str, Any]:
        config = AggregateNodeConfig.from_mapping(raw_config)
        agent = registry.resolve(config.agent)

        items = state.get(config.items_key)
        if not isinstance(items, (list, tuple)) or not items:
            raise AppError(
                f"aggregate {config.agent!r} 的输入字段 {config.items_key!r} 必须是"
                f"非空列表（检查 reducer 是否配到了这个字段），当前为 {items!r}"
            )

        prompt = _build_aggregate_prompt(config, state, items)
        result = _run_agent(agent, (Message.user(prompt),))
        return {config.output_key: result.message.text}

    return node


def _build_plan_prompt(config: PlannerNodeConfig, task: str) -> str:
    lines = [
        "你是任务拆解者。把下面的任务拆成若干**可以并行执行**的子任务。",
        f"最多拆成 {config.max_tasks} 个子任务。",
        "",
        "任务：",
        task,
        "",
    ]
    if config.instructions:
        lines.extend([config.instructions, ""])
    lines.append('只输出一个 JSON 字符串数组，例如 ["子任务一", "子任务二"]，不要解释。')
    return "\n".join(lines)


def _build_aggregate_prompt(
    config: AggregateNodeConfig, state: Mapping[str, Any], items: Any
) -> str:
    lines = [
        "你是结果汇总者。下面是多个子任务各自的执行结果，请合并成一份完整答案。",
        "",
    ]
    original = state.get(config.input_key)
    if original is not None:
        lines.extend(["原始任务：", str(original), ""])
    if config.instructions:
        lines.extend([config.instructions, ""])
    lines.append("子任务结果：")
    for index, item in enumerate(items, start=1):
        lines.append(f"{index}. {item}")
    lines.extend(["", "直接输出合并后的答案。"])
    return "\n".join(lines)


def _parse_tasks(text: str, config: PlannerNodeConfig) -> tuple[str, ...]:
    """解析拆解结果。

    先尝试 JSON 数组（结构化、可靠），失败则按行解析（模型经常无视格式要求）。
    两种都拿不到就报错——**空拆解不能被当成「任务已完成」**，那会让整个流程静默跳过。
    """
    cleaned = _strip_code_fence((text or "").strip())
    if not cleaned:
        raise AppError(f"planner {config.agent!r} 返回了空拆解结果")

    tasks: list[str] = []
    if cleaned.startswith("["):
        try:
            parsed = json.loads(cleaned)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, list):
            tasks = [str(item).strip() for item in parsed if str(item).strip()]

    if not tasks:
        for line in cleaned.splitlines():
            item = _LIST_MARKER.sub("", line).strip()
            if item:
                tasks.append(item)

    if not tasks:
        raise AppError(f"planner {config.agent!r} 没有拆出任何子任务；原始输出：{cleaned[:200]!r}")
    if len(tasks) > config.max_tasks:
        raise AppError(
            f"planner {config.agent!r} 拆出 {len(tasks)} 个子任务，超过上限 {config.max_tasks}"
            "——超量扇出会同时打满下游接口，请提高 max_tasks 或让它拆得更粗"
        )
    return tuple(tasks)


def _strip_code_fence(text: str) -> str:
    """去掉 ``` 包裹。模型输出 JSON 时几乎总会加这个。"""
    if not text.startswith("```"):
        return text
    lines = text.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip()
