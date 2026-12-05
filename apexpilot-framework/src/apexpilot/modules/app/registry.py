"""agent 注册表：图上的节点按**名字**引用 agent。

为什么不是直接放对象：``GraphSpec`` 要能被序列化——存库、发给前端画图、
进检查点。里面塞 ``Agent`` 对象（含 model provider、工具函数）就不可序列化了。
按名引用让图保持为纯数据，agent 实例由应用在内存里持有。
"""

from __future__ import annotations

import threading

from ...agentkit.agent import Agent
from .errors import DuplicateAgentError, UnknownAgentError

__all__ = ("AgentRegistry",)


class AgentRegistry:
    """一个应用一份。**不要**用模块级实例——那会破坏一进程多 app 的隔离。"""

    __slots__ = ("_agents", "_app_id", "_lock")

    def __init__(self, app_id: str = "") -> None:
        self._app_id = app_id
        self._agents: dict[str, Agent] = {}
        self._lock = threading.Lock()

    @property
    def app_id(self) -> str:
        return self._app_id

    def register(self, name: str, agent: Agent) -> None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"agent 名必须是非空字符串，当前为 {name!r}")
        key = name.strip()
        with self._lock:
            if key in self._agents:
                raise DuplicateAgentError(key)
            self._agents[key] = agent

    def resolve(self, name: str) -> Agent:
        with self._lock:
            found = self._agents.get(name)
            known = tuple(sorted(self._agents))
        if found is None:
            raise UnknownAgentError(name, known)
        return found

    def names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._agents))

    def __contains__(self, name: object) -> bool:
        with self._lock:
            return isinstance(name, str) and name in self._agents

    def __len__(self) -> int:
        with self._lock:
            return len(self._agents)

    def __repr__(self) -> str:
        return f"AgentRegistry(app_id={self._app_id!r}, agents={list(self.names())})"
