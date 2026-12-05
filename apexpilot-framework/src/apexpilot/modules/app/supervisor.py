"""supervisor 节点：让模型决定下一步交给谁。

这是「B 主管调度」在图形执行器上的落地方式——**不新造执行器，只加一种节点**。
好处是决策结果经由 ``Command.update`` 进入 state，于是检查点、断线续推、
人工审批对动态调度一样生效。纯 supervisor 实现（自主循环）做不到这点：
LLM 的决策路径在图外，进程一挂就重头跑。

两条硬约束：

1. **模型输出必须对白名单校验**。模型返回一个没注册的节点名时，直接报错，
   不做「就近匹配」——猜错会让流程静默走到错误的分支上。
2. **轮数上限由 state 自己管**。engine 的 ``loop_window`` 靠 (节点, 状态指纹)
   判环，而 supervisor 每轮都会改写 state，指纹必然不同，拦不住。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ...agentkit.engine import Command, NodeFn
from ...agentkit.message import Message
from .errors import AppError, InvalidNodeConfigError
from .nodes import _run_agent
from .registry import AgentRegistry

__all__ = ("SUPERVISOR_NODE_TYPE", "SupervisorNodeConfig", "make_supervisor_node")

SUPERVISOR_NODE_TYPE = "app.supervisor"

#: 塞进提示词的状态摘要上限。全文塞进去会把上下文撑爆，而调度决策通常只看开头。
_STATE_PREVIEW = 2000

#: state 里「框架内部记账字段」的前缀。摘要时排除它们——模型看到 `__steps` 这类数字
#: 容易照着编，而它对决策没有帮助。
#:
#: 这是**约定而非 API**：宿主往 state 里塞自己的 `__xxx` 键会被静默过滤掉。是有意为之
#: （内部键本来就不该进提示词），但也意味着不能靠 `__` 前缀去藏业务数据。显式写成常量
#: 而不是散落的字面量，就是为了让这条约定有地方被读到。
_INTERNAL_KEY_PREFIX = "__"


@dataclass(frozen=True)
class SupervisorNodeConfig:
    """``app.supervisor`` 节点的 config。"""

    agent: str
    """做决策的 agent 名（通常是一个「调度者」人设）。"""

    candidates: tuple[str, ...]
    """允许跳转的节点 id 白名单。模型只能在里面选。"""

    input_key: str = "input"
    output_key: str = "next"
    descriptions: Mapping[str, str] = field(default_factory=dict)
    """节点 id → 一句话说明，给模型看。没有说明时只列 id。"""

    done_token: str = "DONE"
    """表示「结束」的标记。输出它时不跳转，交给出边决定。"""

    max_rounds: int = 10
    rounds_key: str = "__supervisor_rounds"

    def __post_init__(self) -> None:
        if not isinstance(self.agent, str) or not self.agent.strip():
            raise InvalidNodeConfigError(f"agent 必须是非空字符串，当前为 {self.agent!r}")
        object.__setattr__(self, "agent", self.agent.strip())

        candidates = tuple(item.strip() for item in self.candidates)
        if not candidates:
            raise InvalidNodeConfigError(
                "candidates 不能为空——没有可选分支的调度节点无法决定任何事"
            )
        if len(set(candidates)) != len(candidates):
            raise InvalidNodeConfigError(f"candidates 有重复项：{list(candidates)}")
        object.__setattr__(self, "candidates", candidates)

        if self.done_token in candidates:
            raise InvalidNodeConfigError(
                f"done_token {self.done_token!r} 与候选节点重名，会导致「结束」与「跳转」无法区分"
            )
        if self.max_rounds < 1:
            raise InvalidNodeConfigError(f"max_rounds 至少为 1，当前 {self.max_rounds}")
        if not isinstance(self.rounds_key, str) or not self.rounds_key.strip():
            raise InvalidNodeConfigError("rounds_key 必须是非空字符串")

    @classmethod
    def from_mapping(cls, raw: Any) -> SupervisorNodeConfig:
        if not isinstance(raw, Mapping):
            raise InvalidNodeConfigError(
                f"节点 config 必须是映射（dict），当前为 {type(raw).__name__}"
            )
        for required in ("agent", "candidates"):
            if required not in raw:
                raise InvalidNodeConfigError(
                    f"app.supervisor 节点的 config 必须包含 {required} 字段，"
                    f"当前 keys={sorted(raw)}"
                )
        return cls(
            agent=raw["agent"],
            candidates=tuple(raw["candidates"]),
            input_key=raw.get("input_key", "input"),
            output_key=raw.get("output_key", "next"),
            descriptions=raw.get("descriptions") or {},
            done_token=raw.get("done_token", "DONE"),
            max_rounds=raw.get("max_rounds", 10),
            rounds_key=raw.get("rounds_key", "__supervisor_rounds"),
        )


def make_supervisor_node(registry: AgentRegistry) -> NodeFn:
    """构造 ``app.supervisor`` 节点的实现。"""

    def node(raw_config: Mapping[str, Any], state: Mapping[str, Any]) -> Any:
        config = SupervisorNodeConfig.from_mapping(raw_config)

        rounds = _read_rounds(state.get(config.rounds_key))
        if rounds >= config.max_rounds:
            raise AppError(
                f"supervisor 已达最大轮数 {config.max_rounds}（{config.rounds_key}={rounds}）"
                "——流程可能陷入了来回调度，请在图上加收敛条件或调大 max_rounds"
            )

        agent = registry.resolve(config.agent)
        prompt = _build_prompt(config, state)
        result = _run_agent(agent, (Message.user(prompt),))
        decision = _parse_decision(result.message.text, config)

        update = {config.output_key: decision, config.rounds_key: rounds + 1}
        if decision == config.done_token:
            # 结束时不跳转：由出边决定收尾节点，图结构仍是完整的
            return update
        return Command(goto=decision, update=update)

    return node


def _read_rounds(raw: Any) -> int:
    if raw is None:
        return 0
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise AppError(f"轮数计数必须是非负整数，当前为 {raw!r}（{type(raw).__name__}）")
    if raw < 0:
        raise AppError(f"轮数计数不能为负，当前为 {raw}")
    return raw


def _build_prompt(config: SupervisorNodeConfig, state: Mapping[str, Any]) -> str:
    lines = ["你是多 agent 流程的调度者。根据当前状态，决定下一步执行哪个节点。", "", "可选节点："]
    for candidate in config.candidates:
        note = config.descriptions.get(candidate, "")
        lines.append(f"- {candidate}" + (f"：{note}" if note else ""))
    lines.append(f"- {config.done_token}：任务已完成，结束流程")
    lines.extend(["", "当前状态：", _preview(state), "", "只输出一个选项名，不要解释。"])
    return "\n".join(lines)


def _preview(state: Mapping[str, Any]) -> str:
    """状态摘要。截断是必要的：整段对话塞进提示词会挤掉真正有用的指令。"""
    try:
        text = json.dumps(
            {
                key: value
                for key, value in state.items()
                if not key.startswith(_INTERNAL_KEY_PREFIX)
            },
            ensure_ascii=False,
            default=str,
        )
    except (TypeError, ValueError):
        text = str(dict(state))
    if len(text) <= _STATE_PREVIEW:
        return text
    return text[:_STATE_PREVIEW] + "…（已截断）"


def _parse_decision(text: str, config: SupervisorNodeConfig) -> str:
    """从模型输出里解析出选项名。

    匹配顺序：整行精确 → 唯一子串。都失败就报错，**绝不猜**。
    """
    cleaned = (text or "").strip()
    if not cleaned:
        raise AppError(f"supervisor {config.agent!r} 返回了空决策")

    choices = (*config.candidates, config.done_token)

    # 1. 整段就是某个选项（常见：模型只吐一个词）
    if cleaned in choices:
        return cleaned

    # 2. 取最后一行再看（常见：模型先写一段理由，最后一行给结论）
    last_line = next((line.strip() for line in reversed(cleaned.splitlines()) if line.strip()), "")
    if last_line in choices:
        return last_line

    # 3. 唯一子串。多个候选同时出现说明输出有歧义，不能选第一个了事
    hits = [choice for choice in choices if choice in cleaned]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        raise AppError(
            f"supervisor {config.agent!r} 的输出同时提到了多个选项 {hits}，无法判定；"
            f"原始输出：{cleaned[:200]!r}"
        )
    raise AppError(
        f"supervisor {config.agent!r} 的输出不在白名单里（可选：{list(choices)}）；"
        f"原始输出：{cleaned[:200]!r}"
    )
