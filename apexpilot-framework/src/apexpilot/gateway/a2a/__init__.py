"""A2A（智能体间协议）：服务端 + 客户端侧。

分层与 MCP 同构：

- ``models``：协议核心（AgentCard / Part / Message / Task / 状态机），纯数据 + 纯判定
- ``store``：任务存储协议 + 内存实现
- ``server``：三个 JSON-RPC 方法（``message/send`` / ``tasks/get`` / ``tasks/cancel``）
- ``errors``：业务错误码（``-32001..-32099``），与协议层错误分开
- ``client``：三方法 + 六态消费 + 状态观察（``A2AClient`` / ``InProcessTransport``）

**不从 ``gateway.mcp`` 借任何东西**：JSON-RPC 信封已上移到 ``gateway/jsonrpc.py``，
两边共用一份。A2A 不是 MCP 的子集，依赖它会让人误以为两者同源。

不做客户端、不做 ``message/stream``、不做 Push Notification（见
``docs/实施/P3-A2A规格.md`` §2）。
"""

from __future__ import annotations

from .client import (
    A2AClient,
    A2AClientError,
    A2AMethodUnsupportedError,
    A2ARemoteError,
    A2ATransport,
    A2ATransportError,
    InProcessTransport,
)
from .errors import (
    ERROR_INVALID_PART,
    ERROR_INVALID_TRANSITION,
    ERROR_TASK_NOT_CANCELABLE,
    ERROR_TASK_NOT_FOUND,
    ERROR_TASK_TERMINAL,
    A2AError,
    InvalidPartError,
    InvalidTransitionError,
    TaskNotCancelableError,
    TaskNotFoundError,
    TaskTerminalError,
)
from .models import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATES,
    A2ARole,
    AgentCard,
    AgentSkill,
    Artifact,
    DataPart,
    FilePart,
    Message,
    Part,
    Task,
    TaskState,
    TaskStatus,
    TextPart,
    advance,
    parse_part,
    push_message,
)
from .server import METHODS, A2AServer, TaskExecutor
from .store import MemoryTaskStore, TaskStore

__all__ = (
    "ALLOWED_TRANSITIONS",
    "ERROR_INVALID_PART",
    "ERROR_INVALID_TRANSITION",
    "ERROR_TASK_NOT_CANCELABLE",
    "ERROR_TASK_NOT_FOUND",
    "ERROR_TASK_TERMINAL",
    "METHODS",
    "TERMINAL_STATES",
    "A2AClient",
    "A2AClientError",
    "A2AError",
    "A2AMethodUnsupportedError",
    "A2ARemoteError",
    "A2ATransport",
    "A2ATransportError",
    "A2ARole",
    "A2AServer",
    "AgentCard",
    "AgentSkill",
    "Artifact",
    "DataPart",
    "FilePart",
    "InProcessTransport",
    "InvalidPartError",
    "InvalidTransitionError",
    "MemoryTaskStore",
    "Message",
    "Part",
    "Task",
    "TaskExecutor",
    "TaskNotCancelableError",
    "TaskNotFoundError",
    "TaskState",
    "TaskStatus",
    "TaskStore",
    "TaskTerminalError",
    "TextPart",
    "advance",
    "parse_part",
    "push_message",
)
