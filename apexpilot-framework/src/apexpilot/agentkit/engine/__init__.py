"""图执行引擎：把「图 + 节点实现 + 路由函数」跑起来。

三层职责：

- :class:`NodeRegistry` / :class:`RouterRegistry` —— 注册与装配期校验
- :class:`Engine` —— 执行（栈式主循环、子图、并行、reducer、中断恢复）
- :mod:`control` —— 节点返回的控制信号
- :mod:`runcontrol` —— 执行取消（协作式、跨进程、幂等）

设计口径见 ``docs/实施/裁决-Q09.md`` 与 ``docs/实施/P2-T15-spike*``。
"""

from .arunner import AsyncEngine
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
    CANCEL,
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
    current_event_sink,
    emit,
    event_scope,
)
from .registry import NodeFn, NodeRegistry, RouterFn, RouterRegistry
from .runcontrol import (
    CancelRequest,
    MemoryRunControlStore,
    RunCancelled,
    RunControlError,
    RunControlStore,
    RunState,
    check_cancelled,
    current_cancel_request,
)
from .runner import BranchError, Engine, InterruptInfo, Reducer, RunResult
from .runtime import (
    current_runtime,
    reset_runtime_scope,
    runtime_get,
    runtime_scope,
    set_runtime_scope,
)

__all__ = (
    # 执行
    "Engine",
    "AsyncEngine",
    # 取消（Q-19）
    "CANCEL",
    "CancelRequest",
    "MemoryRunControlStore",
    "RunCancelled",
    "RunControlError",
    "RunControlStore",
    "RunState",
    "check_cancelled",
    "current_cancel_request",
    "RunResult",
    "InterruptInfo",
    "BranchError",
    "Reducer",
    "NodeRegistry",
    "RouterRegistry",
    "NodeFn",
    "RouterFn",
    # 运行时上下文（每次运行的外部依赖，不进检查点）
    "current_runtime",
    "runtime_get",
    "runtime_scope",
    "set_runtime_scope",
    "reset_runtime_scope",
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
    # 业务事件：节点与工具在 run() 期间用它发事件
    "emit",
    "current_event_sink",
    "event_scope",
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
