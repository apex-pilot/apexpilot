"""角色协作：多个 agent 围绕同一主题轮流发言，直到收敛。

这是「D 角色协作」——四种编排里最容易做、也最容易做坏的一种。做坏的方式是
真的让所有 agent 共享一个 ``messages`` 列表：A 的发言以 ``assistant`` 身份出现，
轮到 B 时它看到的是「自己说过的话」，角色彻底错乱。

这里改成**每轮重建上下文**：把已有发言拼成一段文本作为 ``user`` 输入，
发言人始终以正确角色回应。代价是 token 略多，收益是每个 agent 的视角干净。

**可恢复性限制（已知且是有意的）**：整场讨论在一个节点里跑完，engine 只能在
节点边界存检查点，所以中途崩溃会重跑整场讨论。角色协作本来就难以做实时快照
（共享会话状态不是可序列化的事实），要可恢复的场景应该用 supervisor（B）——
它的每步决策都进 state。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ...agentkit.engine import NodeFn
from ...agentkit.message import Message
from .errors import AppError, InvalidNodeConfigError
from .nodes import _run_agent
from .registry import AgentRegistry

__all__ = ("GROUP_NODE_TYPE", "GroupNodeConfig", "make_group_node")

GROUP_NODE_TYPE = "app.group"


@dataclass(frozen=True)
class GroupNodeConfig:
    """``app.group`` 节点的 config。"""

    participants: tuple[str, ...]
    """参与讨论的 agent 名，按顺序轮流发言。"""

    input_key: str = "input"
    output_key: str = "output"
    """最后一位发言者的文本。"""

    transcript_key: str = "transcript"
    """完整发言记录（``["[名字] 内容", ...]``）。设为空字符串则不写。"""

    max_turns: int = 6
    """最多发言次数。**必须有上限**：角色协作没有天然的终止条件，靠模型自觉
    结束是幻想，token 会一直烧下去。"""

    stop_token: str = "[DONE]"
    """某位发言人输出里包含它即视为达成结论。空字符串表示只按轮数收敛。"""

    common_instructions: str = ""
    """给所有参与者的共同说明（如「请简短发言」）。"""

    def __post_init__(self) -> None:
        participants = tuple(item.strip() for item in self.participants)
        if not participants:
            raise InvalidNodeConfigError(
                "participants 不能为空——没有参与者的讨论节点不会产生任何输出"
            )
        if len(set(participants)) != len(participants):
            raise InvalidNodeConfigError(f"participants 有重复项：{list(participants)}")
        object.__setattr__(self, "participants", participants)

        for name in ("input_key", "output_key"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise InvalidNodeConfigError(f"{name} 必须是非空字符串，当前为 {value!r}")
        if self.max_turns < 1:
            raise InvalidNodeConfigError(f"max_turns 至少为 1，当前 {self.max_turns}")

    @classmethod
    def from_mapping(cls, raw: Any) -> GroupNodeConfig:
        if not isinstance(raw, Mapping):
            raise InvalidNodeConfigError(
                f"节点 config 必须是映射（dict），当前为 {type(raw).__name__}"
            )
        if "participants" not in raw:
            raise InvalidNodeConfigError(
                f"app.group 节点的 config 必须包含 participants 字段，当前 keys={sorted(raw)}"
            )
        return cls(
            participants=tuple(raw["participants"]),
            input_key=raw.get("input_key", "input"),
            output_key=raw.get("output_key", "output"),
            transcript_key=raw.get("transcript_key", "transcript") or "",
            max_turns=raw.get("max_turns", 6),
            stop_token=raw.get("stop_token", "[DONE]") or "",
            common_instructions=raw.get("common_instructions", "") or "",
        )


def make_group_node(registry: AgentRegistry) -> NodeFn:
    """构造 ``app.group`` 节点的实现。"""

    def node(raw_config: Mapping[str, Any], state: Mapping[str, Any]) -> Mapping[str, Any]:
        config = GroupNodeConfig.from_mapping(raw_config)

        topic = state.get(config.input_key)
        if topic is None or not str(topic).strip():
            raise AppError(
                f"group 节点的输入字段 {config.input_key!r} 不存在或为空"
            )

        # 先把所有参与者解析一遍：跑到第 3 轮才发现某人没注册，前面几轮的 token 就白烧了
        for name in config.participants:
            registry.resolve(name)

        transcript: list[str] = []
        last = ""
        for turn in range(config.max_turns):
            speaker = config.participants[turn % len(config.participants)]
            agent = registry.resolve(speaker)
            prompt = _build_turn_prompt(config, str(topic), speaker, transcript)
            result = _run_agent(agent, (Message.user(prompt),))
            text = result.message.text.strip()
            transcript.append(f"[{speaker}] {text}")
            last = text
            if config.stop_token and config.stop_token in text:
                break

        update: dict[str, Any] = {config.output_key: last}
        if config.transcript_key:
            update[config.transcript_key] = transcript
        return update

    return node


def _build_turn_prompt(
    config: GroupNodeConfig, topic: str, speaker: str, transcript: list[str]
) -> str:
    """为当前发言人重建上下文。

    不直接复用 ``messages`` 列表：那样前一位的发言会以 ``assistant`` 身份出现，
    当前这位就会把自己当成说过那些话的人。
    """
    lines = [f"讨论主题：{topic}", ""]
    if config.common_instructions:
        lines.extend([config.common_instructions, ""])
    if transcript:
        lines.append("【已有发言】")
        lines.extend(transcript)
        lines.append("")
    lines.append(f"现在轮到你（{speaker}）发言，请直接给出你的观点。")
    if config.stop_token:
        lines.append(f"如果你认为讨论已可以结束，请在发言中包含 {config.stop_token}。")
    return "\n".join(lines)
