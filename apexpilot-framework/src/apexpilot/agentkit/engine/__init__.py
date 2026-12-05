"""图执行引擎：把「图 + 节点实现 + 路由函数」跑起来。

三层职责：

- :class:`NodeRegistry` / :class:`RouterRegistry` —— 注册与装配期校验
- :class:`Engine` —— 执行（栈式主循环、子图、并行、reducer、中断恢复）
- :mod:`control` —— 节点返回的控制信号

设计口径见 ``docs/实施/裁决-Q09.md`` 与 ``docs/实施/P2-T15-spike*``。
"""

from .config_schema import config_schema, validate_config
from .control import (
    ON_BRANCH_ERROR_CHOICES,
    Command,
    FanOut,
    NodeInterrupt,
    OnBranchError,
    Send,
    SendBatch,
)
from .errors import (
    EngineError,
    GraphNotRunnableError,
    LoopDetectedError,
    NodeExecutionError,
    NodeVersionError,
    NoRouteError,
    UnknownNodeTypeError,
    UnknownRouterError,
    UnsupportedConfigError,
)
from .events import (
    EVENT_TYPES,
    FANOUT,
    INTERRUPT,
    NODE_END,
    NODE_ERROR,
    NODE_START,
    RESUME,
    RUN_END,
    RUN_START,
    EventSink,
)
from .registry import NodeFn, NodeRegistry, RouterFn, RouterRegistry
from .runner import BranchError, Engine, InterruptInfo, Reducer, RunResult

__all__ = (
    # 执行
    "Engine",
    "RunResult",
    "InterruptInfo",
    "BranchError",
    "Reducer",
    "NodeRegistry",
    "RouterRegistry",
    "NodeFn",
    "RouterFn",
    # 控制信号
    "Command",
    "FanOut",
    "Send",
    "SendBatch",
    "NodeInterrupt",
    "OnBranchError",
    "ON_BRANCH_ERROR_CHOICES",
    # 事件（生产侧契约；存储与推送在 agentkit.stream）
    "EventSink",
    "EVENT_TYPES",
    "RUN_START",
    "NODE_START",
    "NODE_END",
    "NODE_ERROR",
    "FANOUT",
    "INTERRUPT",
    "RESUME",
    "RUN_END",
    # schema
    "config_schema",
    "validate_config",
    # 错误
    "EngineError",
    "GraphNotRunnableError",
    "UnknownNodeTypeError",
    "NodeVersionError",
    "UnknownRouterError",
    "NodeExecutionError",
    "NoRouteError",
    "LoopDetectedError",
    "UnsupportedConfigError",
)
