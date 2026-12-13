"""ApexPilot Kernel —— 零第三方依赖的内核，必装。

对外暴露四类东西：

- :func:`create_app`：工厂，构建 ``App``（不启动服务、不连库、不读 env）
- :class:`~apexpilot.kernel.app.App`：实例外壳（ctx / router / startup / shutdown）
- :class:`~apexpilot.kernel.context.AppContext`：实例隔离的唯一载体
- :class:`~apexpilot.kernel.settings.Settings`：配置 + fail-fast 校验

其余是**能力件**，按需取用，不必全用：模块清单（``module``）、事件与死信（``event``）、
追踪与指标（``trace``）、策略与配额（``policy``）、图结构与校验（``graph``）、
存储接口（``storage``）。

依赖纪律：

- 本包不 import agentkit / gateway / adapters / modules；
- 本包不 import 任何第三方库（fastapi 只在 ``app._build_http_router`` 函数体内惰性 import）；
- import 本包零副作用：不读 env、不建连接、不建 logger、不写全局；
- 任何能力件的状态都挂在实例上，没有模块级单例。
"""

from __future__ import annotations

from .abi import (
    DEPRECATED_SINCE,
    REMOVED_WHEN_HOST_MAJOR,
    SUPPORTED_ABI,
    SUPPORTED_MAJORS,
    AbiCompat,
    audit_supported_majors,
    check_compat,
    parse_abi,
)
from .app import App, create_app
from .archive import (
    ZipPolicy,
    ZipSecurityError,
    safe_extract,
    validate_zip,
)
from .async_chat import (
    AsyncChatStore,
    AsyncInMemoryChatStore,
)
from .audit import (
    REQUIRED_ACTIONS,
    Actor,
    AuditContractError,
    AuditEvent,
    AuditSink,
    AuditTrail,
    LoggingAuditSink,
    NullAuditSink,
    ResourceRef,
    scrub_extra,
)
from .blob_store import BoundedBlobStore
from .budget import (
    Budget,
    BudgetExceededError,
    BudgetTracker,
    is_under_budget,
)
from .cancellation import (
    CancellationToken,
    CancellationTokenSource,
    CancelledError,
    cancel_on_task,
)
from .chat import (
    DEFAULT_PAGE_SIZE as CHAT_DEFAULT_PAGE_SIZE,
)
from .chat import (
    MAX_PAGE_SIZE as CHAT_MAX_PAGE_SIZE,
)
from .chat import (
    MESSAGE_ROLES,
    ChatError,
    ChatInvalidError,
    ChatMessage,
    ChatScope,
    ChatStore,
    Conversation,
    ConversationNotFoundError,
    InMemoryChatStore,
)
from .context import (
    AppContext,
    Policy,
    SessionProvider,
    TaskQueue,
    ToolRegistry,
    flatten_tool_name,
    split_tool_id,
)
from .embedding import EmbeddingError, EmbeddingProvider
from .errors import (
    AbiIncompatibleError,
    ApexPilotError,
    AppStateError,
    CircularDependencyError,
    CronError,
    DuplicateJobError,
    DuplicateModuleError,
    DuplicateNodeError,
    DuplicateToolError,
    GraphSchemaTooNewError,
    GraphValidationError,
    MissingDependencyError,
    ScheduleError,
    SettingsError,
    ToolNotFoundError,
    UnknownModuleError,
    UnreachableNodeError,
)
from .event import DeadLetter, Event, EventBus, EventKind, EventStore, RedeliveryReport
from .execution import (
    ErrorCategory,
    ErrorInfo,
    ExecutionResult,
    fail,
    now_ms,
    ok,
)
from .execution_state import (
    TERMINAL_EXECUTION_STATES,
    TERMINAL_NODE_STATES,
    ExecutionState,
    NodeState,
    is_terminal_execution_state,
    is_terminal_node_state,
    validate_execution_transition,
    validate_node_transition,
)
from .graph import (
    SUPPORTED_SCHEMA_VERSION,
    EdgeSpec,
    GraphSpec,
    GraphValidator,
    NodeSpec,
    Router,
)
from .ids import generate_id, is_valid_id
from .lease import Lease, LeaseLock
from .logging import get_logger
from .memory import (
    SCOPE_TYPES,
    AsyncMemoryStore,
    MemoryEntry,
    MemoryError,
    MemoryHit,
    MemoryInvalidError,
    MemoryScope,
    MemoryStore,
    StaleMemoryError,
)
from .metering import (
    Meter,
    MeterEntry,
    MeteringError,
    Quota,
    QuotaExceededError,
    Recorder,
    UsageEvent,
    UsageTotal,
)
from .metrics import (
    METRIC_NAMES,
    MetricSample,
    MetricsRegistry,
)
from .module import McpExposure, ModuleManifest, ModuleRegistry, NodeDecl, RouterSpec
from .periodic import PeriodicTask
from .plugin import (
    LoadedPlugin,
    PluginLoader,
    PluginLoadError,
    PluginReport,
    PluginStage,
)
from .policy import Action, Decision, PolicyEngine, PolicyRule, Principal
from .policy_rules import (
    AllowAll,
    DenyAll,
    DenyAnonymous,
    RequireAnyScope,
    RequireScope,
    RequireTenant,
    TenantMatch,
)
from .rbac import (
    Effect,
    InsufficientCapabilityError,
    MemoryPolicyStore,
    MemoryRoleStore,
    PolicyStore,
    PolicyUnavailableError,
    RbacDecision,
    RbacEngine,
    Role,
    RoleStore,
    assert_no_cycles,
    capability_matches,
    capability_of,
)
from .rbac import (
    Policy as RbacPolicy,
)
from .scheduler import (
    At,
    Cron,
    Interval,
    Job,
    MisfirePolicy,
    RunRecord,
    Schedule,
    Scheduler,
)
from .settings import TENANT_ISOLATION_APP_MANAGED, VALID_ISOLATIONS, Settings
from .signed_url import SignedUrlPolicy, UrlSigner
from .storage import (
    FileStore,
    ObjectStore,
    RelationalStore,
    StorageError,
    StorageNotConfiguredError,
    unavailable,
)
from .trace import Metrics, Span, SpanExporter, TraceContext, Tracer
from .trace_tree import ExecutionSpan, TraceManager, trace_span
from .vector import (
    DimensionMismatchError,
    VectorError,
    VectorHit,
    VectorRecord,
    VectorStore,
    cosine_similarity,
)
from .workqueue import PriorityTaskQueue, QueueGroup, ResizableSemaphore

__all__ = (
    # 工厂与外壳
    "create_app",
    "App",
    # 审计契约（Q-25）
    "AuditContractError",
    "AuditEvent",
    "AuditSink",
    "AuditTrail",
    "Actor",
    "ResourceRef",
    "NullAuditSink",
    "LoggingAuditSink",
    "REQUIRED_ACTIONS",
    "scrub_extra",
    # 指标聚合（Q-24）
    "MetricsRegistry",
    "MetricSample",
    "METRIC_NAMES",
    # 细粒度权限（Q-17）
    "Effect",
    "Role",
    "RoleStore",
    "MemoryRoleStore",
    "RbacPolicy",
    "PolicyStore",
    "MemoryPolicyStore",
    "RbacEngine",
    "RbacDecision",
    "InsufficientCapabilityError",
    "PolicyUnavailableError",
    "assert_no_cycles",
    "capability_of",
    "capability_matches",
    # ABI 与版本兼容
    "SUPPORTED_ABI",
    "SUPPORTED_MAJORS",
    "DEPRECATED_SINCE",
    "REMOVED_WHEN_HOST_MAJOR",
    "AbiCompat",
    "check_compat",
    "parse_abi",
    "audit_supported_majors",
    # 工具命名
    "split_tool_id",
    "flatten_tool_name",
    # 会话与消息（只追加的账本 + 游标翻页）
    "ChatScope",
    "ChatMessage",
    "ChatStore",
    "Conversation",
    "ConversationNotFoundError",
    "ChatError",
    "ChatInvalidError",
    "InMemoryChatStore",
    "AsyncChatStore",
    "AsyncInMemoryChatStore",
    "MESSAGE_ROLES",
    "CHAT_DEFAULT_PAGE_SIZE",
    "CHAT_MAX_PAGE_SIZE",
    # 上下文与容器
    "AppContext",
    "EventBus",
    "EventKind",
    "RedeliveryReport",
    "ToolRegistry",
    "Policy",
    "TaskQueue",
    "Scheduler",
    "Job",
    "RunRecord",
    "Schedule",
    "Interval",
    "At",
    "Cron",
    "MisfirePolicy",
    # 用量计量
    "Meter",
    "MeterEntry",
    "MeteringError",
    "Quota",
    "QuotaExceededError",
    "Recorder",
    "UsageEvent",
    "UsageTotal",
    "SessionProvider",
    # 事件
    "Event",
    "EventStore",
    "DeadLetter",
    # 模块清单
    "ModuleManifest",
    "McpExposure",
    "RouterSpec",
    "NodeDecl",
    "ModuleRegistry",
    # 追踪与指标
    "TraceContext",
    "Span",
    "SpanExporter",
    "Tracer",
    "Metrics",
    # 执行轨迹树（按 trace_id 聚合，回看用）
    "ExecutionSpan",
    "TraceManager",
    "trace_span",
    # 执行预算（单次执行的刹车；与 metering 的计费台账正交）
    "Budget",
    "BudgetTracker",
    "BudgetExceededError",
    "is_under_budget",
    # 取消令牌（调用树内部的级联取消）
    "CancellationToken",
    "CancellationTokenSource",
    "CancelledError",
    "cancel_on_task",
    # 定间隔后台循环（清理/巡检类任务）
    "PeriodicTask",
    # 归档解压安全（Zip Slip / Zip Bomb）
    "ZipPolicy",
    "ZipSecurityError",
    "validate_zip",
    "safe_extract",
    # 租约锁（单进程；多实例语义见模块文档）
    "Lease",
    "LeaseLock",
    # 可读 ID
    "generate_id",
    "is_valid_id",
    # 策略与配额
    "Principal",
    "Action",
    "Decision",
    "PolicyRule",
    "PolicyEngine",
    # 内置策略规则（Q-12 的运行时落点）
    "RequireScope",
    "RequireAnyScope",
    "DenyAnonymous",
    "RequireTenant",
    "TenantMatch",
    "AllowAll",
    "DenyAll",
    # 租户拓扑（Q-12）
    "VALID_ISOLATIONS",
    "TENANT_ISOLATION_APP_MANAGED",
    # 图结构
    "NodeSpec",
    "EdgeSpec",
    "GraphSpec",
    "Router",
    "GraphValidator",
    "SUPPORTED_SCHEMA_VERSION",
    # 存储
    "RelationalStore",
    "FileStore",
    "ObjectStore",
    "StorageError",
    "StorageNotConfiguredError",
    "unavailable",
    # 嵌入与向量（SPI）
    "EmbeddingProvider",
    "EmbeddingError",
    "VectorStore",
    "VectorRecord",
    "VectorHit",
    "VectorError",
    "DimensionMismatchError",
    "cosine_similarity",
    # 长期记忆（SPI）
    "MemoryStore",
    "AsyncMemoryStore",
    "MemoryEntry",
    "MemoryScope",
    "MemoryHit",
    "MemoryError",
    "MemoryInvalidError",
    "StaleMemoryError",
    "SCOPE_TYPES",
    # 插件装配（事务式：预检 + 回滚）
    "PluginLoader",
    "PluginReport",
    "PluginStage",
    "PluginLoadError",
    "LoadedPlugin",
    # 统一执行结果与标准错误
    "ErrorCategory",
    "ErrorInfo",
    "ExecutionResult",
    "ExecutionState",
    "NodeState",
    "TERMINAL_EXECUTION_STATES",
    "TERMINAL_NODE_STATES",
    "is_terminal_execution_state",
    "is_terminal_node_state",
    "validate_execution_transition",
    "validate_node_transition",
    "ok",
    "fail",
    "now_ms",
    # 配置、日志与异常
    "Settings",
    "SettingsError",
    "get_logger",
    "ApexPilotError",
    "AbiIncompatibleError",
    "AppStateError",
    "ToolNotFoundError",
    "DuplicateToolError",
    "MissingDependencyError",
    "CircularDependencyError",
    "DuplicateModuleError",
    "UnknownModuleError",
    "GraphValidationError",
    "UnreachableNodeError",
    "GraphSchemaTooNewError",
    "DuplicateNodeError",
    "ScheduleError",
    "CronError",
    "DuplicateJobError",
    # 有界落盘 KV（内容寻址 + LRU + TTL）
    "BoundedBlobStore",
    # 短期签名 URL（HMAC + 用途隔离派生）
    "SignedUrlPolicy",
    "UrlSigner",
    # 异步工作队列三件
    "PriorityTaskQueue",
    "QueueGroup",
    "ResizableSemaphore",
)
