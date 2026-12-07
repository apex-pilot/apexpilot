"""ApexPilot AgentKit —— 自研 Agent 运行时，只依赖 ``kernel``。

本批提供三个包，它们是后续 ``agent`` / ``graph`` / ``engine`` 的公共底座：

- :mod:`~apexpilot.agentkit.message`：消息与多模态内容块，含带版本号的序列化；
- :mod:`~apexpilot.agentkit.tool`：工具定义、JSON Schema 生成、参数校验、调用封装；
- :mod:`~apexpilot.agentkit.model`：模型适配抽象，流式与非流式只有一套实现。

依赖纪律：不 import ``gateway`` / ``adapters`` / ``modules``，也不引入第三方库；
``tool`` 与 ``model`` 之间零依赖，只通过 ``message`` 里的 ``ToolCall`` 交换数据。
"""

from __future__ import annotations

from .agent import (
    Agent,
    AgentBudgetExceededError,
    AgentError,
    AgentEvent,
    AgentInputError,
    AgentLimits,
    AgentResult,
    EventType,
    MemoryPolicy,
)
from .compress import SUMMARY_PREFIX, CompressionResult, SummaryCache, compress_history
from .graph import Graph, GraphError, chain
from .idempotency import (
    DEFAULT_TTL_SECONDS,
    IdempotencyStore,
    MemoryIdempotencyStore,
    idempotent,
)
from .memory import HistoryWindow, trim_history
from .message import (
    MESSAGE_SCHEMA_VERSION,
    BlockKind,
    ContentBlock,
    Message,
    MessageError,
    Role,
    ToolCall,
    UnsupportedMessageVersionError,
)
from .model import (
    BaseModelProvider,
    ModelCapabilities,
    ModelCapabilityError,
    ModelChunk,
    ModelContextOverflowError,
    ModelError,
    ModelProvider,
    ModelRateLimitedError,
    ModelResponse,
    ModelTimeoutError,
    Usage,
)
from .prompt import FewShot, PromptError, PromptTemplate, system_message
from .recall import (
    RECALL_PREFIX,
    RecallHit,
    RecallResult,
    default_scorer,
    recall_relevant,
)
from .replay import (
    ArgumentChange,
    ArgumentDiff,
    ConsistencyReport,
    DeterminismPolicy,
    DiffKind,
    FileTapeStore,
    MemoryTapeStore,
    SequenceDiff,
    SequenceError,
    SequenceReport,
    StateMismatch,
    TapeEntry,
    TapeError,
    TapeMissError,
    TapeMode,
    TapeProvider,
    ToolStep,
    compare_sequences,
    diff_states,
    tape_key,
    tool_sequence,
    tool_sequence_from_chunks,
    verify_replay,
)
from .sandbox import (
    Enforced,
    InProcessSandbox,
    IsolationLevel,
    Limits,
    Sandbox,
    SandboxError,
    SandboxRegistry,
    SubprocessSandbox,
)
from .state import State, apply_reducers, fingerprint, merge_value
from .tool import (
    ToolArgumentError,
    ToolError,
    ToolResult,
    ToolSpec,
    UnsupportedTypeError,
    build_schema,
    register_tools,
    tool,
    validate_arguments,
)

__all__ = (
    "ConsistencyReport",
    "DeterminismPolicy",
    "StateMismatch",
    "diff_states",
    "verify_replay",
    "FewShot",
    "Graph",
    "GraphError",
    "HistoryWindow",
    "PromptError",
    "PromptTemplate",
    "State",
    "apply_reducers",
    "chain",
    "fingerprint",
    "merge_value",
    "system_message",
    "trim_history",
    # 单 agent
    "Agent",
    "AgentLimits",
    "MemoryPolicy",
    "AgentEvent",
    "EventType",
    "AgentResult",
    "AgentError",
    "AgentInputError",
    "AgentBudgetExceededError",
    # 消息
    "MESSAGE_SCHEMA_VERSION",
    "Role",
    "BlockKind",
    "ContentBlock",
    "ToolCall",
    "Message",
    "MessageError",
    "UnsupportedMessageVersionError",
    # 模型
    "ModelCapabilities",
    "Usage",
    "ModelChunk",
    "ModelResponse",
    "ModelProvider",
    "BaseModelProvider",
    "ModelError",
    "ModelCapabilityError",
    "ModelContextOverflowError",
    "ModelRateLimitedError",
    "ModelTimeoutError",
    # 工具
    "ToolSpec",
    "ToolResult",
    "ToolError",
    "ToolArgumentError",
    "UnsupportedTypeError",
    "tool",
    "register_tools",
    "build_schema",
    "validate_arguments",
    # 上下文压缩（超窗口时把早期对话压成摘要）
    "compress_history",
    "DEFAULT_TTL_SECONDS",
    "IdempotencyStore",
    "MemoryIdempotencyStore",
    "idempotent",
    "CompressionResult",
    "SummaryCache",
    "SUMMARY_PREFIX",
    # 检索式注入（按 query 把早期历史里的原话捞回来）
    "recall_relevant",
    "RecallResult",
    "RecallHit",
    "FileTapeStore",
    "MemoryTapeStore",
    "TapeEntry",
    "TapeError",
    "TapeMissError",
    "TapeMode",
    "TapeProvider",
    "tape_key",
    # 执行重放 A 层（工具调用序列对比）
    "ToolStep",
    "ArgumentDiff",
    "ArgumentChange",
    "SequenceDiff",
    "SequenceReport",
    "SequenceError",
    "DiffKind",
    "compare_sequences",
    "tool_sequence",
    "tool_sequence_from_chunks",
    "RECALL_PREFIX",
    "default_scorer",
    # 沙箱（可替换的工具执行边界）
    "Sandbox",
    "SandboxError",
    "SandboxRegistry",
    "InProcessSandbox",
    "SubprocessSandbox",
    "Limits",
    "Enforced",
    "IsolationLevel",
)
