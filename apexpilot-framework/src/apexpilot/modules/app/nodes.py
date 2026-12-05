"""节点类型：把 ``agentkit.Agent`` 接进图执行器。

这是四种编排模型（**A 图 / B supervisor / C 分解 / D 角色**）的共同底座：
后三种不需要新的执行器，只需要新的节点类型。这样检查点、流式、审批
三种能力对它们全部自动生效，而不是各造一遍。

**同步/异步的边界**：engine 是纯同步执行器，而 ``Agent.run`` 是 async。
节点里用 ``asyncio.run`` 起一个临时事件循环——前提是当前线程没有在跑的循环。
所以 ``App.arun()`` 把整张图丢到工作线程（``asyncio.to_thread``），节点里才能安全开循环。
在事件循环线程里直接调 ``App.run()`` 会得到一个明确的错误，而不是一句
``asyncio.run() cannot be called from a running event loop``。
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from ...agentkit.agent import Agent, AgentResult
from ...agentkit.engine import NodeFn
from ...agentkit.message import Message
from .errors import AppError
from .models import AgentNodeConfig
from .registry import AgentRegistry

__all__ = ("AGENT_NODE_TYPE", "make_agent_node")

AGENT_NODE_TYPE = "app.agent"


STALE_LOOP_HINT = (
    "app.agent 节点在已有事件循环的线程里被调用。engine 是同步执行器，"
    "节点内部需要自己起一个事件循环。请改用 App.arun()（它会把整张图放到工作线程），"
    "或在非 async 上下文调用 App.run()。"
)


def make_agent_node(registry: AgentRegistry) -> NodeFn:
    """构造 ``app.agent`` 节点的实现。

    用闭包捕获该应用自己的注册表：每个 App 一份 ``NodeRegistry``，
    这样两个 app 的同名 agent 不会串。
    """

    def node(raw_config: Mapping[str, Any], state: Mapping[str, Any]) -> Mapping[str, Any]:
        config = AgentNodeConfig.from_mapping(raw_config)
        agent = registry.resolve(config.agent)
        messages = _to_messages(state.get(config.input_key), config.input_key, config.agent)
        result = _run_agent(agent, messages)
        value: Any = result.message.text
        if config.as_list:
            value = [value]
        return {config.output_key: value}

    return node


def _to_messages(raw: Any, input_key: str, agent_name: str) -> tuple[Message, ...]:
    """把 state 里的输入变成消息序列。

    接受单个字符串、单条 ``Message``、或它们的序列。
    其它类型直接报错：默默把它 ``str()`` 一下，模型会收到一个 Python repr，
    看起来能跑，但输出质量莫名其妙。
    """
    if raw is None:
        raise AppError(
            f"agent {agent_name!r} 的输入字段 {input_key!r} 在 state 里不存在或为 None"
        )
    if isinstance(raw, str):
        return (Message.user(raw),)
    if isinstance(raw, Message):
        return (raw,)
    if isinstance(raw, (list, tuple)):
        items: list[Message] = []
        for index, item in enumerate(raw):
            if isinstance(item, Message):
                items.append(item)
            elif isinstance(item, str):
                items.append(Message.user(item))
            else:
                raise AppError(
                    f"agent {agent_name!r} 的输入 {input_key!r}[{index}] 类型不支持："
                    f"{type(item).__name__}（只接受 str 或 Message）"
                )
        if not items:
            raise AppError(f"agent {agent_name!r} 的输入 {input_key!r} 是空列表")
        return tuple(items)
    raise AppError(
        f"agent {agent_name!r} 的输入 {input_key!r} 类型不支持：{type(raw).__name__}"
        "（只接受 str、Message 或它们的序列）"
    )


def _run_agent(agent: Agent, messages: tuple[Message, ...]) -> AgentResult:
    """在同步上下文里跑一次 agent。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(agent.run(messages))
    raise AppError(STALE_LOOP_HINT)

