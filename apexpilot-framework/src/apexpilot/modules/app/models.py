"""应用编排的数据模型。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ...agentkit.agent import Agent
from .errors import InvalidNodeConfigError

__all__ = ("AgentNodeConfig", "AppAgent")


@dataclass(frozen=True)
class AppAgent:
    """注册进应用的 agent。图上只引用它的 ``name``。"""

    name: str
    agent: Agent

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError(f"name 必须是非空字符串，当前为 {self.name!r}")
        object.__setattr__(self, "name", self.name.strip())
        if not isinstance(self.agent, Agent):
            raise ValueError(
                f"agent {self.name!r} 必须是 agentkit.Agent，当前为 {type(self.agent).__name__}"
            )


@dataclass(frozen=True)
class AgentNodeConfig:
    """``app.agent`` 节点的 config。

    ``input_key`` / ``output_key`` 显式指定从 state 的哪个字段读输入、往哪个字段写结果。
    不自动推导：多 agent 图里同一个 state 有十几个字段，猜错会把上游的结果覆盖掉。
    """

    agent: str
    input_key: str = "input"
    output_key: str = "output"
    as_list: bool = False
    """把结果包成单元素列表再写入。扇出（``SendBatch``）的分支需要它：
    reducer 通常用 ``operator.add`` 合并列表，直接写字符串会把各分支拼成一坨。"""

    def __post_init__(self) -> None:
        for name in ("agent", "input_key", "output_key"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise InvalidNodeConfigError(
                    f"节点 config 的 {name} 必须是非空字符串，当前为 {value!r}"
                )
            object.__setattr__(self, name, value.strip())

    @classmethod
    def from_mapping(cls, raw: Any) -> AgentNodeConfig:
        """从图上声明的 dict 还原。缺 ``agent`` 直接报错——没有它这个节点不知道跑谁。"""
        if not isinstance(raw, Mapping):
            raise InvalidNodeConfigError(
                f"节点 config 必须是映射（dict），当前为 {type(raw).__name__}"
            )
        if "agent" not in raw:
            raise InvalidNodeConfigError(
                f"app.agent 节点的 config 必须包含 agent 字段，当前 keys={sorted(raw)}"
            )
        return cls(
            agent=raw["agent"],
            input_key=raw.get("input_key", "input"),
            output_key=raw.get("output_key", "output"),
            as_list=bool(raw.get("as_list", False)),
        )
