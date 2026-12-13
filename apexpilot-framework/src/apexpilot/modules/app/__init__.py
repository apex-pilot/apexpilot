"""应用编排：一个应用 = 一张图 + 一组 agent。

四种编排模型共用同一套底座：

- **A 图编排**：``app.agent`` 节点 + 边与路由（本包）
- **B 主管调度**、**C 任务分解**、**D 角色协作**：都是新的节点类型，不用新执行器

这样检查点、断线续推、人工审批对四种编排全部自动生效。
"""

from __future__ import annotations

from .app import App
from .bus import AgentBus
from .errors import (
    AppError,
    DuplicateAgentError,
    InvalidNodeConfigError,
    UnknownAgentError,
)
from .group import GROUP_NODE_TYPE, GroupNodeConfig, make_group_node
from .models import AgentNodeConfig, AppAgent
from .nodes import AGENT_NODE_TYPE, make_agent_node
from .planner import (
    AGGREGATE_NODE_TYPE,
    PLANNER_NODE_TYPE,
    AggregateNodeConfig,
    PlannerNodeConfig,
    make_aggregate_node,
    make_planner_node,
)
from .registry import AgentRegistry
from .supervisor import (
    SUPERVISOR_NODE_TYPE,
    SupervisorNodeConfig,
    make_supervisor_node,
)

__all__ = (
    "AgentBus",
    "make_group_node",
    "GroupNodeConfig",
    "GROUP_NODE_TYPE",
    "make_planner_node",
    "make_aggregate_node",
    "PlannerNodeConfig",
    "AggregateNodeConfig",
    "PLANNER_NODE_TYPE",
    "AGGREGATE_NODE_TYPE",
    "AGENT_NODE_TYPE",
    "AgentNodeConfig",
    "AgentRegistry",
    "App",
    "AppAgent",
    "AppError",
    "SUPERVISOR_NODE_TYPE",
    "DuplicateAgentError",
    "InvalidNodeConfigError",
    "UnknownAgentError",
    "SupervisorNodeConfig",
    "make_agent_node",
    "make_supervisor_node",
)
