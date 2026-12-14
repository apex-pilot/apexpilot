"""demo 应用：把 auth + http + metering 装在一起。

用途只有一个：让四件套里「试验台面板真实调用（非 mock）」有东西可调。

**它不是生产样板**：``/auth/dev-token`` 端点在生产里绝不该存在——那是把
签发权直接挂在公网上。这里保留它，是为了让面板能一键拿到 token 而不必
先去某个 IDP 注册账号。
"""

from __future__ import annotations

import asyncio
import gc
import itertools
import json
import os
import secrets
import sys
import tempfile
import threading
import time
import uuid
import warnings
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from apexpilot.adapters.embedding import EmbeddingError, HashingEmbedding, OpenAICompatEmbedding
from apexpilot.adapters.http import (
    LAYER_ORDER,
    AuditMiddleware,
    IdempotencyMiddleware,
    MiddlewareChain,
    Request,
    Response,
    Router,
    TraceContextMiddleware,
    UnifiedResponseMiddleware,
    WebSocketApp,
    WebSocketAuth,
    WebSocketRouter,
    create_asgi_app,
    map_error,
)
from apexpilot.adapters.memory import InMemoryStore
from apexpilot.adapters.session import PooledSessionProvider, SessionPoolError
from apexpilot.adapters.vector import MemoryVectorStore
from apexpilot.agentkit import (
    Agent,
    AgentBudgetExceededError,
    AgentInputError,
    AgentLimits,
    TracingSink,
)
from apexpilot.agentkit.cache import CachePolicy, CachingProvider
from apexpilot.agentkit.checkpoint import (
    AlreadyResumedError,
    AsyncMemoryCheckpointStore,
    AsyncMemoryInterruptStore,
    InterruptStatus,
    MemoryCheckpointStore,
    MemoryInterruptStore,
)
from apexpilot.agentkit.compress import SUMMARY_PREFIX, SummaryCache, compress_history
from apexpilot.agentkit.context import (
    ContextAssembler,
    ContextBudget,
    ContextOverflowError,
    Layer,
)
from apexpilot.agentkit.context import (
    Priority as CtxPriority,
)
from apexpilot.agentkit.engine import (
    EVENT_TYPES,
    AsyncEngine,
    Engine,
    EngineError,
    MemoryRunControlStore,
    NodeInterrupt,
    NodeRegistry,
    RouterRegistry,
    check_cancelled,
    current_event_sink,
    emit,
    event_scope,
    runtime_get,
)
from apexpilot.agentkit.mcp import MCPClient, OAuthClient, OAuthError, OAuthToken, StdioTransport
from apexpilot.agentkit.message import Message, Role, ToolCall
from apexpilot.agentkit.model import (
    BaseModelProvider,
    ModelCapabilities,
    ModelChunk,
    ModelRateLimitedError,
    ModelTimeoutError,
    Usage,
)
from apexpilot.agentkit.recall import recall_relevant
from apexpilot.agentkit.replay import (
    TAPE_SCHEMA_VERSION,
    FileTapeStore,
    TapeMissError,
    TapeMode,
    TapeProvider,
    compare_sequences,
    tool_sequence_from_chunks,
)
from apexpilot.agentkit.sandbox import (
    DockerSandbox,
    EgressDenied,
    EgressPolicy,
    MicroVMSandbox,
    Sandbox,
    SandboxError,
    SandboxRegistry,
)
from apexpilot.agentkit.structured import ResponseFormat, StructuredRunner
from apexpilot.agentkit.tiering import AlwaysOnPolicy, apply_tiers, strip_internal
from apexpilot.agentkit.tool import ToolSpec, register_tools, tool, validate_arguments
from apexpilot.gateway.a2a import (
    A2ARole,
    A2AServer,
    AgentCard,
    AgentSkill,
)
from apexpilot.gateway.a2a import (
    Artifact as A2AArtifact,
)
from apexpilot.gateway.a2a import (
    Message as A2AMessage,
)
from apexpilot.gateway.a2a import (
    Task as A2ATask,
)
from apexpilot.gateway.a2a import (
    TaskState as A2ATaskState,
)
from apexpilot.gateway.a2a import (
    TaskStatus as A2ATaskStatus,
)
from apexpilot.gateway.a2a import (
    TextPart as A2ATextPart,
)
from apexpilot.gateway.a2a import (
    advance as a2a_advance,
)
from apexpilot.gateway.auth import AuthGateway, HmacTokenVerifier, RateLimit, sign_token
from apexpilot.gateway.event import (
    EventGateway,
    EventGatewayError,
    mount_events,
    mount_events_ws,
)
from apexpilot.gateway.jsonrpc import JsonRpcError
from apexpilot.gateway.mcp import MCPServer, mount_sse, mount_streamable
from apexpilot.gateway.model import (
    BreakerPolicy,
    MemoryQuotaLedger,
    ModelGateway,
    ModelGatewayError,
    ModelRoute,
    QuotaLimit,
    RetryPolicy,
    StaticQuotaPolicy,
    grant_with,
)
from apexpilot.kernel import (
    CHAT_DEFAULT_PAGE_SIZE,
    METRIC_NAMES,
    REQUIRED_ACTIONS,
    SUPPORTED_ABI,
    Action,
    Actor,
    AppContext,
    AuditContractError,
    AuditTrail,
    ChatInvalidError,
    ChatScope,
    ConversationNotFoundError,
    EdgeSpec,
    GraphSpec,
    InMemoryChatStore,
    InsufficientCapabilityError,
    LoggingAuditSink,
    McpExposure,
    MemoryError,
    MemoryPolicyStore,
    MemoryRoleStore,
    MemoryScope,
    Meter,
    MetricsRegistry,
    ModuleManifest,
    NodeDecl,
    NodeSpec,
    PluginLoader,
    PolicyEngine,
    PolicyUnavailableError,
    Principal,
    RbacEngine,
    RbacPolicy,
    ResourceRef,
    Settings,
    create_app,
)
from apexpilot.kernel.context import TOOL_NAME_MAX, flatten_tool_name
from apexpilot.kernel.event import Event, EventBus, EventKind
from apexpilot.kernel.policy_rules import DenyAnonymous, RequireScope, TenantMatch

# `Role` 在本文件里已被 agentkit.message 的消息角色占用（Message(role=Role.USER)），
# 直接 import 会被静默遮蔽：构造能过、行为全错。所以显式改名。
from apexpilot.kernel.rbac import Role as KernelRole
from apexpilot.kernel.trace import Tracer
from apexpilot.modules.app import GROUP_NODE_TYPE, App, AppAgent
from apexpilot.modules.chat import ChatService
from apexpilot.modules.connector import (
    CircuitBreaker,
    ConnectorError,
    ConnectorService,
    EchoChannel,
    InboundMessage,
    OutboundMessage,
)
from apexpilot.modules.knowledge import (
    BM25Index,
    ChunkingError,
    Document,
    EmptyQueryError,
    KnowledgeBase,
    MemoryChunkStore,
    chunker_by_name,
    reranker_by_name,
    rrf_fuse,
)
from apexpilot.modules.memory import ExtractionPolicy, MemoryExtractor, MemoryService
from apexpilot.providers import (
    AnthropicProvider,
    FallbackProvider,
    IdleTimeoutProvider,
    OpenAICompatibleProvider,
)
from apexpilot.providers.openai_compat import normalize_base_url

__all__ = ("DemoBundle", "build", "seed_demo")

#: 默认速率：突发 20 次，稳态 5 次/秒。小到能演示 429，大到不阻碍手工调试。
DEFAULT_RATE_LIMIT = RateLimit(capacity=20, refill_per_second=5.0)

#: 内联的 MCP server 源码，用 ``python -c`` 起起来当客户端探针的对端。
#: 只实现三个方法：够完成一次握手 + 列出工具 + 调一次，不碰网络、不要凭证。
_INLINE_MCP_SERVER = """
import json
import sys


def send(payload):
    sys.stdout.write(json.dumps(payload) + "\\n")
    sys.stdout.flush()


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    message = json.loads(line)
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": request_id, "result": {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "inline-echo", "version": "1"}}})
    elif method == "notifications/initialized":
        continue
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": request_id, "result": {"tools": [{
            "name": "echo",
            "description": "Echo the given text back.",
            "inputSchema": {"type": "object",
                            "properties": {"text": {"type": "string"}},
                            "required": ["text"]}}]}})
    elif method == "tools/call":
        arguments = (message.get("params") or {}).get("arguments") or {}
        send({"jsonrpc": "2.0", "id": request_id, "result": {
            "content": [{"type": "text",
                         "text": "echo: " + str(arguments.get("text", ""))}]}})
    elif request_id is not None:
        send({"jsonrpc": "2.0", "id": request_id,
              "error": {"code": -32601, "message": "unknown method"}})
"""


@tool(id="module:demo.echo", description="原样回显输入文本，用来验证 MCP 全链路")
def demo_echo(text: str) -> dict[str, Any]:
    """回显。

    Args:
        text: 要回显的文本
    """
    return {"echo": text}


@tool(id="module:demo.now", description="返回服务器当前时间（UTC ISO 8601）")
def demo_now() -> dict[str, Any]:
    """当前时间。"""
    from datetime import datetime, timezone

    return {"now": datetime.now(timezone.utc).isoformat()}


#: demo 里注册的工具。MCP 只暴露 manifest 白名单里的那些。
DEMO_TOOLS = (demo_echo, demo_now)

#: A2A 能力声明。**纯声明**（规格判断点 10）：它要能被缓存、写进静态文件、被索引
#: 服务抓取；塞进「当前几个任务」这类运行时字段，缓存就永远失效。
DEMO_AGENT_CARD = AgentCard(
    name="apexpilot-demo",
    description="ApexPilot demo 智能体：把收到的话讲一遍（用回显代替真实推理）",
    version="0.1.0",
    url="http://localhost:8000/a2a/rpc",
    skills=(
        AgentSkill(
            id="explain",
            name="解释发布流程",
            description="把发布顺序讲一遍",
            tags=("release", "demo"),
            examples=("把发布顺序讲一遍",),
        ),
    ),
    # 本批不做流式与推送：如实声明，客户端据此决定要不要轮询
    capabilities={"streaming": False, "pushNotifications": False},
)


class _A2ATaskExecutor:
    """demo 的 A2A 执行器：真的调一次模型，把回答放进 artifact。

    不是「返回固定字符串」——A2A 的价值是把「另一个智能体」接进来，executor 不真的
    调模型，面板演示的就是一个空壳。

    消息 ``metadata.interactive`` 为真时先要求补充输入（演示 input-required 链路）。
    """

    def __init__(self, model: BaseModelProvider) -> None:
        self._model = model
        self._asked: set[str] = set()

    async def execute(self, task: A2ATask) -> A2ATask:
        last = task.history[-1]
        wants_input = bool(dict(last.metadata).get("interactive")) and task.id not in self._asked
        if wants_input:
            self._asked.add(task.id)
            return a2a_advance(
                task,
                A2ATaskState.INPUT_REQUIRED,
                message=A2AMessage(
                    role=A2ARole.AGENT,
                    parts=(A2ATextPart(text="要多详细？一句话还是逐步？"),),
                    message_id=f"ask-{task.id}",
                ),
            )
        response = await self._model.ainvoke([Message.user(last.text)])
        return a2a_advance(
            task,
            A2ATaskState.COMPLETED,
            artifacts=(
                A2AArtifact(name="answer", parts=(A2ATextPart(text=response.message.text),)),
            ),
        )


DEMO_MODULE_MANIFEST = ModuleManifest(
    id="demo",
    version="0.1.0",
    abi=f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}",
    provides=("demo.echo", "demo.now"),
    mcp=McpExposure(tools=("echo", "now")),
    description="demo 自带的两个工具：验证 MCP 的 stdio / HTTP / SSE 三种传输",
)


@dataclass(frozen=True)
class DemoBundle:
    """装好的一整套东西。测试与面板都用它，不自己拼。"""

    #: ASGI 应用。可能是裸的 ``ApexHttpApp``，也可能被 ``MiddlewareChain`` 包过；
    #: 两者都是 ASGI callable，调用方式一致。
    app: Any
    gateway: AuthGateway
    knowledge: KnowledgeBase
    memory: MemoryService
    policy: PolicyEngine
    ctx: AppContext
    mcp: MCPServer
    meter: Meter
    models: ModelGateway
    router: Router
    #: 沙箱实现的名字表。内置 inprocess / subprocess，Docker / microVM 由宿主注册。
    sandboxes: SandboxRegistry
    #: 插件加载器（装配是事务：预检 + 回滚）。
    plugins: PluginLoader
    #: 指标聚合器与审计轨迹。面板会先证明「默认关」，再打开钩子看聚合。
    metrics: Any
    audit: Any
    #: 会话池（有上限 + 空闲回收 + 异常丢弃）。面板会真的从它这里借会话。
    sessions: PooledSessionProvider
    #: 连接器：入站幂等 + 出站熔断。面板会真的往里投消息、真的投递。
    connector: ConnectorService
    #: 事件网关：真 SSE 订阅（Q-13 定的 SSE-only）。面板连上就是一条真流，
    #: 不是轮询拼出来的假流。
    events: EventGateway
    #: 执行重放的 tape：落临时目录（录制内容含明文，不写进仓库），进程内共享
    #: 同一个 store，所以「录 → 放 → 未命中」三步是连续的。
    tape_store: FileTapeStore
    #: A2A 服务端（协议核心 + 三个 JSON-RPC 方法；不做客户端）
    a2a: A2AServer
    #: 单 Agent：模型是「先调工具」的假供应商，工具是真函数，
    #: 所以面板点一次能走完 tool_call → tool_result → final
    agent: Agent
    #: 会话与消息：只追加的账本（内存实现），一轮对话会把 user 与 assistant 各落一条
    chat: ChatService
    secret: str
    #: 记忆自动抽取器（Q-18.1）：面板会真的喂几轮对话，看记忆怎么被合并
    extractor: Any
    #: WS 订阅端点（Q-16）：``/events/ws``，与 SSE 共用同一个 EventGateway 实例。
    #: 外面包了一层 WebSocketAuth——浏览器 WS 不能带 Authorization 头，凭证只能走
    #: ``?token=``，没有这层 principal 就是 None，连上立刻被 1008 踢掉。
    websocket: Any


class _DemoEventStore:
    """内存事件存储：保留最近 ``capacity`` 条，offset 是 1-based 递增的整数。

    **不是生产实现**：进程内、环形丢弃、重启即空。放进 demo 是为了让
    「至少一次」能真的被演示——没 store 的话断线重连只能「从新事件开始」，
    而那不叫续推。宿主接 Redis / Kafka / SQL 时照下面两个方法的契约实现即可：

    - ``append(event) -> offset``：返回本次事件的 offset，**严格递增**；
    - ``read_since(offset, limit) -> [Event]``：按 offset 递增返回 ``offset`` 之后的，
      并且**把 offset 填进返回的事件上**（保留了环形上限时，序号推断出的 offset 是错的）。
    """

    def __init__(self, capacity: int = 200) -> None:
        if capacity < 1:
            raise ValueError(f"capacity 至少为 1，当前 {capacity}")
        self._capacity = capacity
        self._events: dict[int, Event] = {}
        self._next = 0
        self._lock = threading.Lock()

    def append(self, event: Event) -> int:
        with self._lock:
            self._next += 1
            self._events[self._next] = event
            while len(self._events) > self._capacity:
                self._events.pop(min(self._events))
            return self._next

    def read_since(self, offset: int, limit: int) -> list[Event]:
        with self._lock:
            keys = sorted(key for key in self._events if key > offset)
            return [
                # 把 offset 挂回事件：客户端要拿它当下一轮的 Last-Event-ID
                replace(self._events[key], offset=key)
                for key in keys[:limit]
            ]


@dataclass(frozen=True)
class _Assembly:
    """把 ``AppContext`` 包成插件契约要求的 ``app.ctx`` 形状。

    demo 的外壳是 ``ApexHttpApp``（只有 ``_state``，没有 ``ctx``），而插件契约
    （``apex plugin new`` 生成的骨架）写的是 ``app.ctx.modules``。这层桥接就是为了
    让两边对得上——比改插件契约便宜，也比给 HTTP 外壳强塞一个 ctx 干净。
    """

    ctx: AppContext


class _BadRequest(Exception):
    """demo 内部的参数错误，由 handler 自己翻译成 400。"""


class _Forbidden(Exception):
    """策略拒绝了这次操作，由 handler 翻译成 403。

    单独一类而不是复用 ``gateway`` 的 scope 异常：这里的拒绝可能来自任意规则
    （匿名 / scope / 租户归属），而理由文本由规则给出，不该被截成一句「无权限」。
    """


def _principal_of(request: Request) -> Principal:
    """取当前请求的发起方。未携带凭证时 ``Request.principal`` 已是一个匿名主体。"""
    return request.principal


class _EchoProvider(BaseModelProvider):
    """假供应商：回显用户最后一句，并报一份固定 usage。

    它的职责是让网关的路由/scope/配额/记账被**真实驱动**，不是模拟某个供应商
    的 HTTP 协议——真适配器由宿主实现（那才是 ``ModelProvider`` 的用途）。

    分片发送而不是一次给完，是为了让"流式聚合""取最后一片的 usage"这些路径
    在 demo 里也真的走到，而不是只在单测里走到。
    """

    def __init__(
        self,
        model_id: str,
        *,
        input_tokens: int = 12,
        output_tokens: int = 8,
        pieces: int = 3,
    ) -> None:
        self._model_id = model_id
        self._input_tokens = input_tokens
        self._output_tokens = output_tokens
        self._pieces = max(1, pieces)

    @property
    def model_id(self) -> str:
        return self._model_id

    async def _astream(self, messages, *, tools, **options) -> Any:
        prompt = messages[-1].text if messages else ""
        reply = f"[{self._model_id}] 收到：{prompt}"
        step = max(1, len(reply) // self._pieces)
        for start in range(0, len(reply), step):
            piece = reply[start : start + step]
            last = start + step >= len(reply)
            yield ModelChunk(
                delta_text=piece,
                usage=(
                    Usage(input_tokens=self._input_tokens, output_tokens=self._output_tokens)
                    if last
                    else None
                ),
                finish_reason="stop" if last else None,
            )


class _FactProvider(BaseModelProvider):
    """按 ``payload`` 回固定 JSON 的假抽取模型。

    面板要演示的是**合并与幂等**，不是模型能力。让「模型抽到了什么」可编辑，
    才能反复制造「同一个 key 两次不同值」这种关键场景——真模型不会乖乖配合。
    """

    def __init__(self, model_id: str = "demo/extractor") -> None:
        self._model_id = model_id
        self.payload: dict[str, Any] = {"facts": []}
        self.fail = False
        self.calls = 0

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities(structured_output="json_object")

    async def _astream(self, messages, *, tools, **options) -> Any:
        self.calls += 1
        if self.fail:
            # 演示「抽取失败不拖垮主链路」：这里抛，上层 flush 只累加 dropped
            raise ModelTimeoutError("demo 抽取模型故意失败")
        yield ModelChunk(
            delta_text=json.dumps(self.payload, ensure_ascii=False),
            usage=Usage(input_tokens=20, output_tokens=10),
            finish_reason="stop",
        )


class _FlakyProvider(BaseModelProvider):
    """可以「按需坏几次」的假供应商。

    韧性面板要演示「重试 → 降级 → 熔断」，这三件事都需要**可复现的失败**。用计数器
    而不是随机失败：面板上点「让它坏 3 次」必须真的坏 3 次，随机失败会让人怀疑
    是配置没生效还是运气不好——那正好把这个面板的价值抹掉。
    """

    def __init__(self, model_id: str, *, delegate: BaseModelProvider) -> None:
        self._model_id = model_id
        self._delegate = delegate
        self.fails_left = 0
        self.calls = 0

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def capabilities(self) -> ModelCapabilities:
        # 透传被代理 provider 的能力：网关不看这个，但 Agent 会（工具/视觉校验）
        return self._delegate.capabilities

    def fail_next(self, times: int) -> None:
        self.fails_left = max(0, int(times))

    async def _astream(self, messages, *, tools, **options) -> Any:
        self.calls += 1
        if self.fails_left > 0:
            self.fails_left -= 1
            # 用 ModelTimeoutError 而不是通用 RuntimeError：它会被归到 retryable
            # 的 timeout 分类，正是要演示的那条路径
            raise ModelTimeoutError(f"{self._model_id} 故意超时（还剩 {self.fails_left} 次）")
        async for chunk in self._delegate._astream(messages, tools=tools, **options):
            yield chunk


class _ToolFirstProvider(BaseModelProvider):
    """先发起一次工具调用、拿到结果再作答的假模型。

    职责只有一个：让 Agent 的 ``tool_call → tool_result → final`` 三条路径在 demo 里
    被**真实驱动**。不做推理，也不模拟任何供应商的 HTTP 协议（那是适配器的事）。

    判断「第几轮」用历史里有没有 ``role=tool``，不用计数器：计数器会在并发点击时
    串台，而历史是每次调用的入参，天然自带上下文。
    """

    def __init__(self, model_id: str, *, tool_id: str, arguments: dict[str, Any]) -> None:
        self._model_id = model_id
        self._tool_id = tool_id
        self._arguments = dict(arguments)

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def capabilities(self) -> ModelCapabilities:
        # 基类默认「不支持工具」；这台假模型要发起调用，必须如实覆写，
        # 否则 Agent 把 tools 传下来时会被能力校验直接拒掉
        return ModelCapabilities(supports_tools=True)

    async def _astream(self, messages, *, tools=(), **options) -> Any:
        tool_message = next((m for m in reversed(messages) if m.role is Role.TOOL), None)
        if tool_message is None:
            # 第一轮只发起调用、不给文本：模型同时给文本和调用时，多数实现会
            # 把文本当最终答复而丢掉调用
            yield ModelChunk(
                delta_tool_calls=(
                    ToolCall(
                        id="call-demo-1",
                        name=self._tool_id,
                        arguments=dict(self._arguments),
                    ),
                ),
                finish_reason="tool_calls",
            )
            return
        answer = f"[demo/agent] 工具返回：{tool_message.text}"
        for start in range(0, len(answer), 12):
            yield ModelChunk(delta_text=answer[start : start + 12])
        yield ModelChunk(
            usage=Usage(input_tokens=24, output_tokens=len(answer)),
            finish_reason="stop",
        )


@tool(id="demo.clock")
def demo_clock() -> str:
    """返回服务端当前的 UTC 时间（RFC 3339）。"""
    return datetime.now(UTC).isoformat()


class _DemoSession:
    """一条假会话。``hits`` 记录它被借过几次，面板据此判断「复用了还是新建了」。

    为什么不是真连接：demo 里没有数据库。池的行为（上限 / 复用 / 回收 / 异常丢弃）
    与连接是什么无关，用一个带计数的对象就能把这些行为全部驱动出来；换成真连接
    只是把 factory 换掉，池本身不动。
    """

    __slots__ = ("closed", "hits", "id")

    def __init__(self, session_id: int) -> None:
        self.id = session_id
        self.hits = 0
        self.closed = False


class _SummaryProvider(BaseModelProvider):
    """demo 用的摘要供应商：不接真模型，但**真的走一遍** compress 的调用链。

    面板要看的是「压缩有没有发生、走了几次模型、失败了怎么降级」，不是摘要文笔。
    所以它只做三件事：能被计数、能按需失败、能按需变慢（触发超时降级）。
    """

    def __init__(self) -> None:
        self.calls = 0
        self.fail = False
        self.delay = 0.0

    @property
    def model_id(self) -> str:
        return "demo/summarizer"

    async def _astream(self, messages, *, tools=(), **options: Any) -> Any:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("摘要供应商返回 500（demo 故意制造）")
        # transcript 每行形如 ``user: …``：按它数一下有几轮，让摘要看起来像真的读过
        transcript = messages[0].text if messages else ""
        turns = transcript.count("\nuser: ") + (1 if transcript.startswith("user: ") else 0)
        yield ModelChunk(
            delta_text=(
                f"用户先后提出 {max(turns, 1)} 条要求；已确定按方案 A 推进，审计日志保留；"
                "未完成：上线前补压测。"
            ),
            finish_reason="stop",
        )


def build(
    *,
    secret: str | None = None,
    rate_limit: RateLimit | None = DEFAULT_RATE_LIMIT,
) -> DemoBundle:
    """装配 demo 应用。

    :param secret: 不传则**每次启动随机生成**。随机而不是写死：写死的密钥进了
        仓库就等于公开密钥，那个坏习惯就是架构 §6.3 点名的「密钥默认值」问题的来源。
        代价是重启后旧 token 失效——demo 场景正好顺便演示 401。
    """
    resolved = secret or secrets.token_urlsafe(32)
    gateway = AuthGateway(HmacTokenVerifier(resolved), rate_limit=rate_limit)
    meter = Meter(max_events=200)

    # 观测与审计：**默认关**。面板会先验证「未设钩子时零记账」，再打开钩子看聚合。
    metrics = MetricsRegistry()
    audit = AuditTrail(LoggingAuditSink())

    # 细粒度权限（Q-17）：角色按租户隔离，ABAC 策略在角色之上再加条件。
    # 角色链刻意做单链继承（viewer ← editor ← admin）：面板上能直接看到
    # 「只给 editor，也自动拿到 viewer 的 doc:read」。
    roles = MemoryRoleStore()
    # 注意用 KernelRole：`Role` 在本文件里已被 agentkit.message 的消息角色占用，
    # 直接写 Role 会静默变成消息角色（构造能过，行为全错）
    roles.add_role(KernelRole("viewer", frozenset({"doc:read", "knowledge:read"})))
    roles.add_role(KernelRole("editor", frozenset({"doc:write"}), inherits="viewer"))
    roles.add_role(KernelRole("admin", frozenset({"doc:delete", "user:*"}), inherits="editor"))
    roles.assign("alice", "demo", "viewer")
    # bob 是 admin：面板上由他来演"改别人的角色"（分配受 user:* 保护）
    roles.assign("bob", "demo", "admin")
    rbac_policies = MemoryPolicyStore()
    # 与角色是"与"关系：admin 明明有 doc:delete，这条 deny 照样把它按住
    rbac_policies.add(
        RbacPolicy("no-delete-in-demo", effect="deny", capability="doc:delete", tenants=("demo",))
    )
    # 白名单语义：写了这条，doc:write 就只在 owner 是自己时成立
    rbac_policies.add(RbacPolicy("own-docs-only", capability="doc:write", owner_only=True))
    rbac = RbacEngine(roles, rbac_policies)

    # 执行重放：tape 写临时目录而不是仓库。两个理由——录制内容含明文
    # （规格 §5 明说不自动脱敏，交给录的人负责），以及 demo 的重录不应弄脏工作区。
    # 进程内共享同一个 store，「录 → 放 → 未命中」三步才是连续的。
    tape_store = FileTapeStore(Path(tempfile.mkdtemp(prefix="apexpilot-tape-")) / "demo-tape.json")

    # 两档限额同时生效（窗口 + 累计），任一超限即拒——正是裁决要求的「两种口径都要」。
    # 韧性演示用的档位：故意会超时，配了重试 + 显式降级 + 熔断。
    # 三个策略都只挂在 flaky 上，别的路由保持"不重试不降级"，默认行为照旧。
    flaky = _FlakyProvider("demo/flaky", delegate=_EchoProvider("demo/flaky-echo"))
    models = ModelGateway(
        [
            ModelRoute("smart", _EchoProvider("demo/smart"), description="通用档，无 scope 要求"),
            ModelRoute(
                "flaky",
                flaky,
                description="会超时的档：重试 2 次 → 降级到 smart；连续 3 次失败后熔断 10s",
                fallbacks=("smart",),
                retry=RetryPolicy(max_attempts=2, base_delay=0.05, max_delay=0.2, jitter="none"),
                breaker=BreakerPolicy(failure_threshold=3, window_seconds=60, open_seconds=10),
            ),
            # premium 要求额外 scope：默认 token 里没有，界面上改个名字就能看到 403
            ModelRoute(
                "premium",
                _EchoProvider("demo/premium", input_tokens=40, output_tokens=20),
                requires_scope="model:premium",
                description="高档，需要 model:premium",
            ),
        ],
        quota_policy=StaticQuotaPolicy(
            grant_with(
                QuotaLimit("daily", 10_000, window_seconds=86_400),
                QuotaLimit("lifetime", 100_000),
            )
        ),
        ledger=MemoryQuotaLedger(),
        meter=meter,
    )
    # 知识库：嵌入与向量都用标准库实现。共享同一套存储，策略（切分/重排）按请求
    # 现建——KnowledgeBase 只持有引用，不持有状态，所以换策略不用重建索引。
    knowledge_stores = {
        "embeddings": HashingEmbedding(dim=256),
        "vectors": MemoryVectorStore(),
        "chunks": MemoryChunkStore(),
    }
    knowledge = KnowledgeBase(meter=meter, **knowledge_stores)

    def _knowledge(chunker: str = "structure", reranker: str = "keyword") -> KnowledgeBase:
        return KnowledgeBase(
            chunker=chunker_by_name(chunker),
            reranker=reranker_by_name(reranker),
            meter=meter,
            **knowledge_stores,
        )

    # 长期记忆：与知识库共用标准库实现，但**各自一套向量库**。共用会把「共享语料」
    # 和「用户私有记忆」混进同一个近邻空间——检索时互相污染，而且按 scope 过滤
    # 也就失去意义了。
    memory = MemoryService(
        InMemoryStore(),
        embeddings=HashingEmbedding(dim=256),
        vectors=MemoryVectorStore(),
    )

    # 策略：三规则组合演示「与」语义。admin 路由用它挡，/policy/check 也用它。
    policy = PolicyEngine("demo")
    policy.add_rule(DenyAnonymous())
    policy.add_rule(RequireScope("admin"))
    policy.add_rule(TenantMatch())

    # AppContext 只为验证 Q-12 的 tenant_key：isolation 可由环境变量切到 shared，
    # 切过去后 /policy/tenant 就会返回主体租户而不是 app_id
    isolation = (os.environ.get("APEX_DEMO_ISOLATION") or "isolated").strip().lower()
    settings = Settings(
        app_name="apexpilot-demo",
        isolation=isolation,
        tenant_isolation="app_managed" if isolation == "shared" else None,
    ).validate()
    app_ctx = AppContext(app_id="apexpilot-demo", settings=settings)

    # demo 自带的工具：MCP 只暴露 manifest 白名单里的两个（echo / now）
    register_tools(app_ctx.tool_registry, DEMO_TOOLS)
    app_ctx.modules.register(DEMO_MODULE_MANIFEST)
    mcp = MCPServer(
        specs=DEMO_TOOLS,
        modules=app_ctx.modules,
        registry=app_ctx.tool_registry,
        server_name="apexpilot-demo",
        instructions="demo 工具：echo 回显文本，now 返回服务器时间",
    )

    # 沙箱实现的名字表。demo 只装了内置两项（inprocess / subprocess）；
    # 宿主在这里 register 自己的 Docker / microVM —— SDK 不内置它们，
    # 那两者都要求外部守护进程与镜像，做进 SDK 就把「轻量可嵌入」变成假的
    sandboxes = SandboxRegistry()
    plugins = PluginLoader(_Assembly(app_ctx))
    # A2A：服务端侧。executor 真调一次模型，所以面板上的 artifact 是模型真产出的
    a2a = A2AServer(card=DEMO_AGENT_CARD, executor=_A2ATaskExecutor(_EchoProvider("demo/a2a")))
    # 单 Agent。模型是假的（发起一次工具调用就够），但执行链是真的：
    # 工具由 Agent 自己解析、执行、把结果回灌给模型，再拿最终答复。
    agent_demo = Agent(
        name="demo-agent",
        instructions="你是 demo 智能体：先用 demo.clock 查到当前时间，再用一句话回答用户。",
        model=_ToolFirstProvider("demo/agent", tool_id="demo.clock", arguments={}),
        tools=(demo_clock,),
        limits=AgentLimits(max_steps=4),
    )
    # 运行时模型配置（Q-28）：用户从面板把自己的模型接进来，让 /agent/run 真的走它。
    # 只存进程内存 —— 不落盘（磁盘上留一份明文 key 不可接受）、不回显完整 key、
    # 不做多租户（一个 demo 进程服务一个人）。空 dict = 未配置 = 走脚本 provider。
    runtime_model: dict[str, Any] = {}
    # 会话与消息：账本是内存实现，重启即空（生产换一张表，协议只有五个方法）
    chat = ChatService(InMemoryChatStore())

    # 会话池：真池，不是数组模拟。``max_size=2`` + ``acquire_timeout=0.2`` 让
    # 「上限真的挡住了」一次点击就能看到（并发 4 个借，2 个成功 2 个超时）；
    # 空闲回收 30s —— 比面板一次操作长，不至于你还在看就被回收了。
    session_seq = itertools.count(1)
    session_created = [0]
    session_borrowed = [0]

    def _open_session() -> _DemoSession:
        session_created[0] += 1
        return _DemoSession(next(session_seq))

    def _close_session(conn: _DemoSession) -> None:
        conn.closed = True

    sessions = PooledSessionProvider(
        _open_session,
        max_size=2,
        idle_timeout=30.0,
        acquire_timeout=0.2,
        closer=_close_session,
    )

    # 摘要供应商 + 缓存：缓存是「连点两次，第二次不再调模型」的证明点。
    summarizer = _SummaryProvider()
    summary_cache = SummaryCache(capacity=4)

    # 连接器：熔断阈值 3 次 / 5 秒——面板上连点三次就打开，等 5 秒再点就能看到半开。
    # 通道用标准库实现的 EchoChannel：它把消息收进内存并返回编号，``fail`` 开关用来造假故障。
    connector = ConnectorService(
        circuit=CircuitBreaker(failure_threshold=3, open_seconds=5.0),
    )
    connector.register(EchoChannel("echo"))

    # 事件网关：Q-13 定的 SSE-only。store 是 demo 内存实现（保留最近 200 条），
    # 所以「至少一次」在这里是真能续推的——断开重连带 Last-Event-ID 回来即可补课。
    # 白名单只放业务域与观测两类：通配是内部能力，对外暴露等于把工具调用、
    # 模型记账、别的租户的事件全广播出去。
    events = EventGateway(
        EventBus(app_id="apexpilot-demo", store=_DemoEventStore(capacity=200)),
        allowed_topics=("domain.", "telemetry."),
    )

    # 记忆自动抽取（Q-18.1）：模型是可编辑 payload 的假 provider——面板要能重复
    # 制造「同一个 key 两次不同值」这种场景，真模型不会乖乖配合
    fact_provider = _FactProvider()
    extractor = MemoryExtractor(
        memory,
        fact_provider,
        policy=ExtractionPolicy(every_turns=3, token_threshold=0),
    )

    router = Router()

    def events_publish(request: Request) -> Response:
        """发一条事件。**面板用它造数**。

        scope 与订阅分开（``event:publish`` ≠ ``event:subscribe``）：能看不一定能写，
        合成一个的话，只想看现场的人就顺带拿到了写权限。
        """
        gateway.require_scope(request.principal, "event:publish")
        payload = _as_object(request.json())
        topic = str(payload.get("topic") or "").strip()
        body = payload.get("payload") or {}
        if not isinstance(body, Mapping):
            raise _BadRequest("payload 应为 JSON 对象")
        # 租户由令牌决定，而不是请求体说了算——否则任何人都能伪造别家的事件
        tenant = request.principal.tenant_id
        if tenant and "tenant" not in body and "tenant_id" not in body:
            body = {**body, "tenant": tenant}
        # kind 可选：显式声明投递类别，不填就沿用主题前缀规则
        kind_raw = payload.get("kind")
        kind = None
        if kind_raw is not None:
            try:
                kind = EventKind(str(kind_raw))
            except ValueError as exc:
                raise _BadRequest(
                    f"kind 只能是 {[k.value for k in EventKind]} 之一，收到 {kind_raw!r}"
                ) from exc
        event = events.publish(topic, dict(body), kind=kind)
        _record(meter, request, ok=True)
        return Response.json(
            {
                "type": event.type,
                "kind": event.kind.value if event.kind is not None else None,
                "event_id": event.event_id,
                "offset": event.offset,
                "replay": "offset" if events.replay_available else "none",
            }
        )

    def events_stats(request: Request) -> Response:
        """网关统计。无副作用，面板打开就调（用来显示有没有人在订阅）。"""
        gateway.require_scope(request.principal, "event:subscribe")
        _record(meter, request, ok=True)
        return Response.json(events.stats())

    def healthz(_request: Request) -> Response:
        return Response.json({"ok": True, "service": "apexpilot-demo"})

    # ------------------------------------------------------ 中间件演示端点
    def mw_unified(request: Request) -> Response:
        """统一响应演示：这个路径被 ``UnifiedResponseMiddleware`` 接管。

        业务侧只管返回自己的 JSON——包成 ``{code, message, data, trace_id}`` 是
        中间件的事，不要在这里手写一遍（手写两份迟早不一致）。
        """
        _record(meter, request, ok=True)
        return Response.json(
            {
                "endpoint": "mw/unified",
                "subject": getattr(request.principal, "subject_id", ""),
                "note": "业务返回的原样内容在 data 里",
            }
        )

    def mw_idempotent(request: Request) -> Response:
        """幂等演示：同 ``Idempotency-Key`` 只会真的执行一次。

        计数存在 ``app_state`` 里而不是用时间戳——用时间戳的话并发重放也能“看起来
        不同”，看不出幂等到底生效没有。
        """
        orders = request.app_state.setdefault("mw_orders", [])
        orders.append(getattr(request.principal, "subject_id", ""))
        _record(meter, request, ok=True)
        return Response.json({"serial": len(orders), "executed": True}, status=201)

    def mw_chain(request: Request) -> Response:
        """链的实际装配情况。

        返回三样东西：``declared``（架构声明的 10 层，永不随装配变化）、``layers``
        （本宿主实际装了哪些）、``order``（实际执行顺序，统一响应被提到最前）。
        三者放一起才能看出「没装某层」和「装错顺序」的区别。
        """
        chain = request.app_state.get("middleware_chain")
        _record(meter, request, ok=True)
        return Response.json(
            {
                "declared": [layer.value for layer in LAYER_ORDER],
                "layers": [layer.value for layer in chain.layers()] if chain else [],
                "order": [layer.value for layer in chain.order()] if chain else [],
            }
        )

    def dev_token(request: Request) -> Response:
        """签发一个开发用令牌。**公开端点，所以自己限流**。"""
        _enforce_public_limit(gateway, request)
        payload = _as_object(request.json())
        scopes = payload.get("scopes", ["chat"])
        if isinstance(scopes, str):
            scopes = [scopes]
        token = sign_token(
            resolved,
            subject=str(payload.get("sub") or "demo-user"),
            tenant=(str(payload["tenant"]) if payload.get("tenant") else None),
            scopes=scopes,
            expires_in=float(payload.get("expires_in") or 3600.0),
        )
        _record(meter, request, ok=True)
        return Response.json({"access_token": token, "token_type": "Bearer"})

    def whoami(request: Request) -> Response:
        principal = request.principal
        _record(meter, request, ok=True)
        return Response.json(
            {
                "subject": principal.subject_id,
                "tenant": principal.tenant_id,
                "scopes": sorted(principal.scopes),
                "anonymous": principal.is_anonymous,
            }
        )

    def echo(request: Request) -> Response:
        """需要 ``chat`` scope。用来演示 403 与 scope 判定。"""
        gateway.require_scope(request.principal, "chat")
        payload = _as_object(request.json())
        _record(meter, request, ok=True)
        return Response.json({"received": payload})

    def usage(_request: Request) -> Response:
        totals = meter.totals()
        entries = meter.entries()
        return Response.json(
            {
                "totals": {
                    "calls": totals.calls,
                    "failures": totals.failures,
                    "tokens": totals.total_tokens,
                    "duration": round(totals.duration, 4),
                },
                "by_route": [
                    {
                        "name": entry.name,
                        "calls": entry.total.calls,
                        "failures": entry.total.failures,
                    }
                    for entry in entries
                    if entry.kind == "http"
                ],
                "dropped": meter.dropped,
            }
        )

    async def model_invoke(request: Request) -> Response:
        """非流式模型调用。走网关：路由 → scope → 配额 → provider → 记账。"""
        payload = _as_object(request.json())
        name = str(payload.get("model") or "smart")
        text = str(payload.get("message") or "").strip()
        if not text:
            raise _BadRequest("message 不能为空")
        response = await models.ainvoke(request.principal, name, [Message.user(text)])
        _record(meter, request, ok=True)
        return Response.json(
            {
                "model": name,
                "text": response.message.text,
                "finish_reason": response.finish_reason,
                "usage": _usage_dict(response.usage),
            }
        )

    async def model_stream(request: Request) -> Response:
        """逐片收集后**一次性**返回。

        本端点故意不推流：它回的是聚合结果（``chunks`` 数组），适合脚本与断言。
        要真流式（边收边推）就走 ``POST /model/stream/sse``——两条路共用同一个
        ``ModelGateway.astream``，所以路由/scope/配额/结算完全一致，只差传输形状。

        早期这里写着「宿主把响应收齐再写」，已不成立：``Response.stream_response``
        交给 ASGI 层分块，自研宿主收到 ``more_body=True`` 就立即 flush（见
        ``asgi_server.py``）。现在不推流是本端点的**选择**，不是宿主限制。
        """
        payload = _as_object(request.json())
        name = str(payload.get("model") or "smart")
        text = str(payload.get("message") or "").strip()
        if not text:
            raise _BadRequest("message 不能为空")
        pieces: list[str] = []
        usage: Usage | None = None
        async for chunk in models.astream(request.principal, name, [Message.user(text)]):
            if chunk.delta_text:
                pieces.append(chunk.delta_text)
            if chunk.usage is not None:
                usage = chunk.usage
        _record(meter, request, ok=True)
        return Response.json(
            {
                "model": name,
                "chunks": pieces,
                "text": "".join(pieces),
                "usage": _usage_dict(usage),
                # streamed=false 现在表示「本端点返回聚合体」，不再表示「宿主做不到」
                "streamed": False,
                "sse_endpoint": "/model/stream/sse",
            }
        )

    async def model_stream_sse(request: Request) -> Response:
        """真 SSE：从网关收到一片就推一片，**不攒**。

        ``delay_ms`` 只服务演示：``_EchoProvider`` 是同步产出的，不加停顿的话
        所有片会在一毫秒内推完——客户端仍然能看到多个独立的 event，但肉眼看不出
        「一边产一边推」。生产环境里这个间隔由模型本身的速度决定。

        错误已经发不出 HTTP 状态码（头已先行），所以只能用 ``event: error`` 告知；
        这也是 SSE 的固有代价，不是这里偷懒。
        """
        payload = _as_object(request.json())
        name = str(payload.get("model") or "smart")
        text = str(payload.get("message") or "").strip()
        if not text:
            raise _BadRequest("message 不能为空")
        delay_ms = _integer_in_range(payload.get("delay_ms"), "delay_ms", 0, 2000, default=60)

        async def _events() -> AsyncIterator[bytes]:
            pieces: list[str] = []
            usage: Usage | None = None
            ok = True
            try:
                async for chunk in models.astream(request.principal, name, [Message.user(text)]):
                    if chunk.delta_text:
                        pieces.append(chunk.delta_text)
                        yield _sse_event(
                            "chunk", {"index": len(pieces) - 1, "text": chunk.delta_text}
                        )
                        if delay_ms:
                            await asyncio.sleep(delay_ms / 1000.0)
                    if chunk.usage is not None:
                        usage = chunk.usage
            except Exception as exc:  # noqa: BLE001 - 头已发，只能作为事件上报
                ok = False
                yield _sse_event(
                    "error", {"code": "stream_error", "message": f"{type(exc).__name__}: {exc}"}
                )
            finally:
                # 与 /model/stream 一致：结算在 finally 里，客户端中途断开也计账
                _record(meter, request, ok=ok)
            if ok:
                yield _sse_event(
                    "done",
                    {
                        "model": name,
                        "text": "".join(pieces),
                        "chunks": len(pieces),
                        "usage": _usage_dict(usage),
                    },
                )

        return Response.stream_response(
            _events(),
            headers={
                "content-type": "text/event-stream; charset=utf-8",
                "cache-control": "no-cache",
                "connection": "keep-alive",
                # 反代（nginx 默认开 proxy_buffering）不关掉就会把流攒起来再吐
                "x-accel-buffering": "no",
            },
        )

    def model_quota(request: Request) -> Response:
        """当前主体的各档配额用量。"""
        snapshots = models.quota_state(request.principal)
        _record(meter, request, ok=True)
        return Response.json(
            {
                "subject": request.principal.subject_id,
                "routes": [route.name for route in models.routes()],
                "limits": [
                    {
                        "name": snap.name,
                        "used": snap.used,
                        "limit": snap.limit,
                        "remaining": snap.remaining,
                        "window_seconds": snap.window_seconds,
                        "exhausted": snap.exhausted,
                    }
                    for snap in snapshots
                ],
            }
        )

    def model_resilience_state(request: Request) -> Response:
        """韧性配置 + 熔断器实时状态 + flaky 档剩余失败次数。

        把「配置」和「实时状态」放在同一个响应里：面板上要能一眼看出「阈值是 3」
        与「现在已经是 open」——分成两个接口就得靠人脑对齐，而排障时最缺的就是这个。
        """
        _record(meter, request, ok=True)
        return Response.json(
            {
                "routes": [
                    {
                        "name": route.name,
                        "fallbacks": list(route.fallbacks),
                        "retry": (
                            None
                            if route.retry is None
                            else {
                                "max_attempts": route.retry.max_attempts,
                                "base_delay": route.retry.base_delay,
                                "max_delay": route.retry.max_delay,
                                "jitter": route.retry.jitter,
                                "retry_on": sorted(route.retry.retry_on),
                            }
                        ),
                        "breaker": (
                            None
                            if route.breaker is None
                            else {
                                "failure_threshold": route.breaker.failure_threshold,
                                "window_seconds": route.breaker.window_seconds,
                                "open_seconds": route.breaker.open_seconds,
                                "half_open_max_calls": route.breaker.half_open_max_calls,
                            }
                        ),
                    }
                    for route in models.routes()
                ],
                "breakers": models.breaker_state(),
                "flaky": {"fails_left": flaky.fails_left, "calls": flaky.calls},
                "note": "没配 retry/fallbacks/breaker 的路由，行为与没有韧性层完全一致",
            }
        )

    async def model_resilience_flaky(request: Request) -> Response:
        """让 flaky 档接下来坏几次（0 = 立刻恢复）。"""
        body = _as_object(request.json())
        flaky.fail_next(int(body.get("fails", 0) or 0))
        _record(meter, request, ok=True)
        return Response.json({"fails_left": flaky.fails_left})

    async def model_resilience_try(request: Request) -> Response:
        """经网关真调一次指定档，把「走了哪条路」原样报出来。

        不返回"成功/失败"两个词就完：``requested_route`` 与 ``text`` 里的 provider
        前缀能直接看出这次是主路由答的还是降级路由答的——这是降级唯一可信的证据。
        """
        body = _as_object(request.json())
        route = str(body.get("route") or "flaky").strip()
        started = time.perf_counter()
        try:
            response = await models.ainvoke(request.principal, route, [Message.user("ping")])
        except ModelGatewayError as exc:
            _record(meter, request, ok=False)
            return Response.json(
                {
                    "ok": False,
                    "code": exc.code,
                    "message": str(exc),
                    "requested_route": route,
                    "retry_after": getattr(exc, "retry_after", None),
                    "breakers": models.breaker_state(),
                    "flaky": {"fails_left": flaky.fails_left, "calls": flaky.calls},
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                }
            )
        _record(meter, request, ok=True)
        return Response.json(
            {
                "ok": True,
                "requested_route": route,
                "text": response.message.text,
                "finish_reason": response.finish_reason,
                "breakers": models.breaker_state(),
                "flaky": {"fails_left": flaky.fails_left, "calls": flaky.calls},
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            }
        )

    def _rbac_principal(request: Request) -> Principal:
        """demo 的租户固定为 ``demo``。

        dev-token 里可以不带 tenant，但角色是**按租户隔离**的，空租户会让「这条分配
        属于谁」不确定——于是同一个 token 换个端点就可能从有权限变成没权限。
        """
        base = request.principal
        return Principal(
            subject_id=base.subject_id,
            tenant_id=base.tenant_id or "demo",
            scopes=base.scopes,
            is_anonymous=base.is_anonymous,
        )

    def _policy_dict(policy: RbacPolicy) -> dict[str, Any]:
        return {
            "name": policy.name,
            "effect": policy.effect,
            "capability": policy.capability,
            "tenants": list(policy.tenants),
            "owner_only": policy.owner_only,
            "context_equals": dict(policy.context_equals),
            "require_scopes": sorted(policy.require_scopes),
        }

    def rbac_state(request: Request) -> Response:
        """角色表 + 分配 + 本租户策略 + 当前主体实际拿到的 capability。"""
        who = _rbac_principal(request)
        tenant = who.tenant_id or "demo"
        _record(meter, request, ok=True)
        return Response.json(
            {
                "tenant": tenant,
                "subject": who.subject_id,
                "subject_roles": list(roles.roles_of(who.subject_id, tenant)),
                # 展开继承链后的并集：面板上要能看见"实际拿到了什么"，而不是自己算
                "subject_capabilities": sorted(roles.capabilities_of(who.subject_id, tenant)),
                "roles": [
                    {
                        "name": role.name,
                        "capabilities": sorted(role.capabilities),
                        "inherits": role.inherits,
                        "tenant_id": role.tenant_id,
                    }
                    for role in roles.roles()
                ],
                "assignments": [
                    {"tenant": item[0], "subject": item[1], "roles": list(item[2])}
                    for item in roles.assignments()
                ],
                "policies": [_policy_dict(item) for item in rbac_policies.policies_for(tenant)],
                "note": "capability = resource:verb；角色给能力，策略再收紧（与关系）",
            }
        )

    async def rbac_check(request: Request) -> Response:
        """判一次「能不能做这件事」，把三态结果与理由码原样返回。"""
        body = _as_object(request.json())
        resource = str(body.get("resource") or "doc").strip()
        verb = str(body.get("verb") or "read").strip()
        context = body.get("context")
        if not isinstance(context, dict):
            context = {}
        # 面板上最常演的两件事：owner 是不是自己、环境是不是 prod
        if "owner" in body:
            context = {**context, "owner": body.get("owner")}
        if "env" in body:
            context = {**context, "env": body.get("env")}

        decision = rbac.check(_rbac_principal(request), Action(resource, verb, context))
        _record(meter, request, ok=decision.allowed)
        return Response.json(
            {
                "capability": f"{resource}:{verb}",
                "effect": decision.effect.value,
                "policy_effect": decision.policy_effect.value,
                "reason_code": decision.reason_code,
                "reason": decision.reason,
                "roles": list(decision.roles),
                "matched": list(decision.matched),
            }
        )

    async def rbac_assign(request: Request) -> Response:
        """改角色分配。**只有持有 user:* 的人能改**——否则谁都能给自己提权。"""
        who = _rbac_principal(request)
        tenant = who.tenant_id or "demo"
        gate = rbac.check(who, Action("user", "assign", {"tenant": tenant}))
        if not gate.allowed:
            _record(meter, request, ok=False)
            return Response.error(403, gate.reason_code, f"无权修改角色分配：{gate.reason}")

        body = _as_object(request.json())
        subject = str(body.get("subject") or "").strip()
        names = body.get("roles") or []
        if not subject:
            raise _BadRequest("subject 不能为空")
        if not isinstance(names, list):
            raise _BadRequest("roles 必须是数组")
        # 先 revoke 再 assign：面板要能演示"降权"（传空数组 = 收掉全部角色），
        # 而不只是"加权"。两者都做才不会出现"旧角色还在、新角色叠加"的假象。
        existing = [
            item[2] for item in roles.assignments() if item[0] == tenant and item[1] == subject
        ]
        if existing:
            roles.revoke(subject, tenant, *existing[0])
        roles.assign(subject, tenant, *[str(name) for name in names])
        _record(meter, request, ok=True)
        return Response.json(
            {
                "subject": subject,
                "tenant": tenant,
                "roles": list(roles.roles_of(subject, tenant)),
                "capabilities": sorted(roles.capabilities_of(subject, tenant)),
            }
        )

    async def model_governed(request: Request) -> Response:
        """经网关跑一次**真 Agent**：证明 ``provider_for`` 把 agent 纳入了准入与记账。

        每次请求现建 Agent —— principal 每请求不同，provider 必须现绑。把 provider
        固化在应用启动时会让所有用户记到同一个身份上（反例见
        ``examples/providers/gateway_provider.py`` 的 ``_dont_do_this``）。

        ``vendor_model`` 单独给出，是为了让面板能对照「调用方看到的名字（路由）」与
        「底层供应商 model_id」确实是两个东西 —— 前者经网关，后者只在装配时可见。
        """
        payload = _as_object(request.json())
        name = str(payload.get("model") or "smart")
        text = str(payload.get("message") or "").strip()
        if not text:
            raise _BadRequest("message 不能为空")

        route = models.route(name)  # 路由名写错在这里就报错，而不是空跑一轮
        before = {snap.name: snap.used for snap in models.quota_state(request.principal)}
        agent = Agent(
            name="governed-demo",
            instructions="你是 demo：用一句话回答用户。",
            model=models.provider_for(request.principal, name),
            limits=AgentLimits(max_steps=2),
        )
        result = await agent.run([Message.user(text)])
        after = {snap.name: snap.used for snap in models.quota_state(request.principal)}
        _record(meter, request, ok=True)

        capabilities = agent.model.capabilities
        return Response.json(
            {
                "subject": request.principal.subject_id,
                "model": agent.model.model_id,
                "vendor_model": route.provider.model_id,
                "capabilities": {
                    "supports_tools": capabilities.supports_tools,
                    "supports_streaming": capabilities.supports_streaming,
                    "supports_vision": capabilities.supports_vision,
                },
                "text": result.message.text,
                "usage": _usage_dict(result.usage),
                "steps": result.steps,
                "ledger": [
                    {
                        "name": key,
                        "before": before.get(key, 0),
                        "after": after[key],
                        "delta": after[key] - before.get(key, 0),
                    }
                    for key in sorted(after)
                ],
            }
        )

    async def mcp_client_probe(request: Request) -> Response:
        """MCP **客户端**的真跑探针：起一个内联 stdio server，走完握手 + 调用。

        和两个模型探针不一样，这里**真的完成了一次往返**——server 是我们自己用
        ``-c`` 起的进程，不碰网络、不要凭证。所以「面板能点」就等于「客户端真能用」，
        没有「装配通了但对面没通」的模糊地带。
        """
        payload = _as_object(request.json())
        text = str(payload.get("text") or "hello").strip() or "hello"

        transport = StdioTransport([sys.executable, "-c", _INLINE_MCP_SERVER])
        async with MCPClient(transport, name="inline", timeout=10.0) as client:
            tools = await client.list_tools()
            output = await client.call_tool("echo", {"text": text})

        _record(meter, request, ok=True)
        return Response.json(
            {
                "transport": "stdio",
                "server": client.server_info.get("name"),
                "protocol_version": client.protocol_version,
                "tools": [tool["name"] for tool in tools],
                "input": text,
                "output": output,
                "note": "真跑：内联 stdio server 已完成 initialize + tools/list + tools/call",
            }
        )

    async def model_openai_compat_probe(request: Request) -> Response:
        """内置协议适配器的**装配自检**：不发真实请求。

        demo 没有供应商凭证，也不该在面板点击时打外网。所以这里只验证「参数合法 +
        能立起来 + 能力声明 + model_id 归属」，并如实报告环境里配没配 key。

        真实调用要宿主给 ``api_key`` 与可达端点 —— 这一步刻意不做，因为「面板能点」
        与「供应商真的通了」是两件事，混在一起会让前者冒充后者。
        """
        payload = _as_object(request.json())
        model = str(payload.get("model") or "gpt-4o-mini").strip()
        base_url = str(payload.get("base_url") or "https://api.openai.com/v1").strip()
        vendor = str(payload.get("vendor") or "openai-compat").strip()
        if not model:
            raise _BadRequest("model 不能为空")
        if not base_url.startswith(("http://", "https://")):
            raise _BadRequest("base_url 必须带 http:// 或 https:// 前缀")

        configured = bool(os.environ.get("OPENAI_API_KEY"))
        provider = OpenAICompatibleProvider(
            # 自检不需要真凭证；注入空 transport 保证这一层不碰网络
            api_key=os.environ.get("OPENAI_API_KEY") or "probe-unconfigured",
            model=model,
            base_url=base_url,
            vendor=vendor,
            transport=lambda _body: (),
        )
        capabilities = provider.capabilities
        _record(meter, request, ok=True)
        return Response.json(
            {
                "model_id": provider.model_id,
                "vendor": vendor,
                "model": model,
                "base_url": base_url,
                "capabilities": {
                    "supports_tools": capabilities.supports_tools,
                    "supports_streaming": capabilities.supports_streaming,
                    "supports_vision": capabilities.supports_vision,
                },
                "configured": configured,
                "note": "装配自检：未发真实请求（demo 没有供应商凭证）",
            }
        )

    async def model_anthropic_probe(request: Request) -> Response:
        """Anthropic Messages 协议的装配自检：同样**不发真实请求**。

        与 ``/model/openai-compat/probe`` 分开而不是合并成一个「protocol=」参数：两者的
        必填字段不一样（这个协议 ``max_tokens`` 必填、``system`` 是顶层字段），合成一个
        端点会逼面板向两边都传用不上的参数。
        """
        payload = _as_object(request.json())
        model = str(payload.get("model") or "claude-3-5-sonnet-latest").strip()
        base_url = str(payload.get("base_url") or "https://api.anthropic.com").strip()
        vendor = str(payload.get("vendor") or "anthropic").strip()
        # 不能写 `payload.get("max_tokens") or 4096`：0 是 falsy，会被静默改成 4096，
        # 调用方以为限制了 0，实际拿到 4096 —— 测试就是靠这条抓到的
        raw_max = payload.get("max_tokens")
        max_tokens = 4096 if raw_max is None or raw_max == "" else int(raw_max)
        if not model:
            raise _BadRequest("model 不能为空")
        if not base_url.startswith(("http://", "https://")):
            raise _BadRequest("base_url 必须带 http:// 或 https:// 前缀")
        if max_tokens < 1:
            raise _BadRequest("max_tokens 必须是正整数")

        configured = bool(os.environ.get("ANTHROPIC_API_KEY"))
        provider = AnthropicProvider(
            api_key=os.environ.get("ANTHROPIC_API_KEY") or "probe-unconfigured",
            model=model,
            base_url=base_url,
            vendor=vendor,
            max_tokens=max_tokens,
            transport=lambda *_args: (),
        )
        capabilities = provider.capabilities
        _record(meter, request, ok=True)
        return Response.json(
            {
                "model_id": provider.model_id,
                "vendor": vendor,
                "model": model,
                "base_url": base_url,
                "max_tokens": max_tokens,
                "capabilities": {
                    "supports_tools": capabilities.supports_tools,
                    "supports_streaming": capabilities.supports_streaming,
                    "supports_vision": capabilities.supports_vision,
                },
                "configured": configured,
                "note": "装配自检：未发真实请求（demo 没有供应商凭证）",
            }
        )

    async def knowledge_ingest(request: Request) -> Response:
        """入库一篇纯文本。同 doc_id 重复入库是整体替换。"""
        payload = _as_object(request.json())
        doc_id = str(payload.get("doc_id") or "").strip()
        text = str(payload.get("text") or "")
        if not doc_id:
            raise _BadRequest("doc_id 不能为空")
        if not text.strip():
            raise _BadRequest("text 不能为空")
        chunker_name = str(payload.get("chunker") or "structure")
        kb = _knowledge(chunker=chunker_name)
        result = await kb.ingest(
            Document(
                doc_id=doc_id,
                title=str(payload.get("title") or doc_id),
                text=text,
            ),
            max_chars=int(payload.get("max_chars") or 800),
            overlap=int(payload.get("overlap") or 100),
        )
        _record(meter, request, ok=True)
        return Response.json(
            {
                "doc_id": result.doc_id,
                "chunks": result.chunks,
                "dimension": result.dimension,
                "chunker": chunker_name,
            }
        )

    async def knowledge_search(request: Request) -> Response:
        """检索。重排策略按请求现选，用来对比三套策略的排序差异。"""
        payload = _as_object(request.json())
        query = str(payload.get("query") or "")
        top_k = int(payload.get("top_k") or 3)
        reranker_name = str(payload.get("reranker") or "keyword")
        kb = _knowledge(reranker=reranker_name)
        hits = await kb.search(query, top_k=top_k)
        _record(meter, request, ok=True)
        return Response.json(
            {
                "query": query,
                "reranker": reranker_name,
                "hits": [
                    {
                        "chunk_id": hit.chunk.chunk_id,
                        "doc_id": hit.chunk.doc_id,
                        "index": hit.chunk.index,
                        "title": hit.chunk.meta.get("title", ""),
                        "heading": hit.chunk.meta.get("heading"),
                        "text": hit.chunk.text,
                        "score": round(hit.score, 6),
                        "vector_score": (
                            None if hit.vector_score is None else round(hit.vector_score, 6)
                        ),
                        "rerank_score": (
                            None if hit.rerank_score is None else round(hit.rerank_score, 6)
                        ),
                    }
                    for hit in hits
                ],
            }
        )

    def _scope(payload: Mapping[str, Any]) -> MemoryScope:
        """从 payload / query 里取 scope。非法组合由 ``MemoryScope`` 自己报错。"""
        scope_type = str(payload.get("scope_type") or "").strip()
        scope_id = str(payload.get("scope_id") or "").strip()
        if not scope_type:
            raise _BadRequest("scope_type 不能为空（app / tenant / user / thread）")
        if not scope_id:
            raise _BadRequest("scope_id 不能为空")
        return MemoryScope(scope_type, scope_id)

    async def memory_put(request: Request) -> Response:
        """写入一条记忆。同 scope+kind+key 是覆盖，不是追加。"""
        payload = _as_object(request.json())
        scope = _scope(payload)
        kind = str(payload.get("kind") or "").strip()
        key = str(payload.get("key") or "").strip()
        if not kind:
            raise _BadRequest("kind 不能为空")
        if not key:
            raise _BadRequest("key 不能为空")
        if "value" not in payload:
            raise _BadRequest("value 不能为空")
        expected = payload.get("expected_version")
        entry = await memory.put(
            scope,
            kind,
            key,
            payload["value"],
            text=None if payload.get("text") is None else str(payload["text"]),
            expected_version=None if expected is None else int(expected),
        )
        _record(meter, request, ok=True)
        return Response.json(
            {
                "scope_type": entry.scope.type,
                "scope_id": entry.scope.id,
                "kind": entry.kind,
                "key": entry.key,
                "version": entry.version,
                "updated_at": entry.updated_at.isoformat(),
            }
        )

    def memory_items(request: Request) -> Response:
        """列出某个 scope 下的记忆（最近的在前）。"""
        scope = _scope(request.query)
        kind = request.query.get("kind") or None
        prefix = request.query.get("prefix") or None
        limit = int(request.query.get("limit") or 50)
        list_hits = memory.items(scope, kind=kind, prefix=prefix, limit=limit)
        _record(meter, request, ok=True)
        return Response.json(
            {
                "scope_type": scope.type,
                "scope_id": scope.id,
                "count": len(list_hits),
                "items": [
                    {
                        "kind": item.kind,
                        "key": item.key,
                        "value": item.value,
                        "text": item.text,
                        "version": item.version,
                        "updated_at": item.updated_at.isoformat(),
                    }
                    for item in list_hits
                ],
            }
        )

    async def memory_recall(request: Request) -> Response:
        """召回。语义开启时走向量，关掉时退化为子串——响应里标明是哪一种。"""
        payload = _as_object(request.json())
        scope = _scope(payload)
        query = str(payload.get("query") or "")
        hits = await memory.recall(
            query,
            scope,
            kind=(str(payload["kind"]) if payload.get("kind") else None),
            top_k=int(payload.get("top_k") or 5),
        )
        _record(meter, request, ok=True)
        return Response.json(
            {
                "query": query,
                "semantic": memory.semantic_enabled,
                "hits": [
                    {
                        "kind": hit.entry.kind,
                        "key": hit.entry.key,
                        "value": hit.entry.value,
                        "text": hit.entry.text,
                        "score": round(hit.score, 6),
                    }
                    for hit in hits
                ],
            }
        )

    def memory_extract_state(request: Request) -> Response:
        """抽取器的计数与结构化档位。``dropped`` 是最该被盯的数。"""
        _record(meter, request, ok=True)
        return Response.json(
            {
                "stats": extractor.stats(),
                "policy": {
                    "every_turns": extractor.policy.every_turns,
                    "token_threshold": extractor.policy.token_threshold,
                    "kind": extractor.policy.kind,
                    "max_history": extractor.policy.max_history,
                },
            }
        )

    async def memory_extract(request: Request) -> Response:
        """喂几轮对话 → 抽一次 → 立刻给出结果、计数与当前记忆。

        生产里用 ``observe()``（后台、不阻塞）；面板要立刻看到结论，所以这里显式
        ``await flush()``。两者共用同一段合并逻辑，只是调用时机不同。
        """
        payload = _as_object(request.json())
        # 默认按「当前主体」记忆：面板上不必每次填 scope，但要能显式指定
        scope_payload = dict(payload)
        scope_payload.setdefault("scope_type", "user")
        scope_payload.setdefault("scope_id", request.principal.subject_id)
        scope = _scope(scope_payload)
        turns = payload.get("turns") or []
        if not isinstance(turns, list) or not turns:
            raise _BadRequest("turns 必须是非空数组：抽的是对话，不是空气")
        facts = payload.get("facts")
        if facts is not None and not isinstance(facts, list):
            raise _BadRequest("facts 必须是数组（模拟模型抽到的候选）")
        # 面板显式指定"模型抽到了什么"，并可选让模型故意失败
        fact_provider.payload = {"facts": list(facts or [])}
        fact_provider.fail = bool(payload.get("fail"))

        result = await extractor.flush(scope, [str(item) for item in turns])
        _record(meter, request, ok=result.ok)
        items = memory.items(scope, kind=extractor.policy.kind)
        return Response.json(
            {
                "ok": result.ok,
                "candidates": result.candidates,
                "written": [entry.key for entry in result.written],
                "skipped": result.skipped,
                "superseded": result.superseded,
                "dropped": result.dropped,
                "via": result.via,
                "error": result.error,
                "stats": extractor.stats(),
                "items": [
                    {
                        "key": entry.key,
                        "value": entry.value,
                        "version": entry.version,
                        "superseded": list(entry.meta.get("superseded", ())),
                    }
                    for entry in items
                ],
            }
        )

    async def memory_forget(request: Request) -> Response:
        """删除一条记忆。scope 走 query——DELETE 带 body 在不少客户端/代理上会被丢。"""
        scope = _scope(request.query)
        removed = await memory.forget(scope, request.params["kind"], request.params["key"])
        _record(meter, request, ok=True)
        return Response.json({"removed": removed})

    def policy_check(request: Request) -> Response:
        """演示三规则的判定：匿名 → scope → 租户归属。"""
        payload = _as_object(request.json())
        principal = _principal_of(request)
        action = Action(
            resource=str(payload.get("resource") or "order"),
            verb=str(payload.get("verb") or "read"),
            context=(
                {"resource_tenant": payload["resource_tenant"]}
                if "resource_tenant" in payload
                else {}
            ),
        )
        decision = policy.evaluate(principal, action)
        _record(meter, request, ok=decision.allowed)
        return Response.json(
            {
                "allowed": decision.allowed,
                "policy": decision.policy_name,
                "reason": decision.reason,
                "principal": {
                    "subject": principal.subject_id,
                    "tenant": principal.tenant_id,
                    "scopes": sorted(principal.scopes),
                    "anonymous": principal.is_anonymous,
                },
            }
        )

    def policy_tenant(request: Request) -> Response:
        """演示 Q-12 的 tenant_key：isolated 返回 app_id，shared 返回主体租户。"""
        principal = _principal_of(request)
        _record(meter, request, ok=True)
        try:
            key = app_ctx.tenant_key(None if principal.is_anonymous else principal)
        except Exception as exc:  # shared 下没 principal 时 AppStateError
            return Response.json(
                {
                    "isolation": app_ctx.isolation,
                    "tenant_key": None,
                    "error": str(exc),
                }
            )
        return Response.json(
            {
                "isolation": app_ctx.isolation,
                "tenant_key": key,
                "subject": principal.subject_id,
            }
        )

    def kernel_instance_isolation(request: Request) -> Response:
        """同进程建 N 个 app，逐项验证六类容器互不可见。

        这是 SDK 的核心卖点之一（插件生态要求一个宿主进程里装多个应用），但它长期
        只有测试能证明。这里把它做成可点的：**在基准实例上做一次操作，读其余实例是否
        看见**——比「测试全绿」更能说明问题，也能看出是哪一类容器漏了。
        """
        _principal_of(request)
        _record(meter, request, ok=True)
        payload = _as_object(request.json())
        try:
            # 上限 4：两个已足够证明「互不可见」，再多只是拖慢面板
            count = max(2, min(4, int(payload.get("app_count") or 2)))
        except (TypeError, ValueError):
            raise _BadRequest(
                f"app_count 必须是整数，当前为 {payload.get('app_count')!r}"
            ) from None

        apps = [create_app(Settings(app_name=f"iso-{index}", env="test")) for index in range(count)]
        base, others = apps[0], apps[1:]
        for app in apps:
            app.startup()
        try:
            checks: list[dict[str, Any]] = []

            base.ctx.tool_registry.register("module:iso.echo", lambda: "A")
            checks.append(
                {
                    "container": "tool_registry",
                    "how": f"基准注册 module:iso.echo，其余 {len(others)} 个查 has()",
                    "isolated": not any(
                        other.ctx.tool_registry.has("module:iso.echo") for other in others
                    ),
                }
            )

            base.ctx.event_bus.subscribe("demo.iso", lambda _event: None)
            checks.append(
                {
                    "container": "event_bus",
                    "how": "基准订阅 demo.iso，其余数 handlers_of()",
                    "isolated": not any(
                        other.ctx.event_bus.handlers_of("demo.iso") for other in others
                    ),
                }
            )

            # 策略：给基准加 RequireScope("admin")，看其余实例上是否也命中这条规则。
            # 用 policy_name 而不是 allowed：PolicyEngine 的默认是**拒绝**，两边都
            # allowed=False，拿它判会得出「永远没隔离」的错误结论（第一版就踩了）。
            base.ctx.policy.add_rule(RequireScope("admin"))
            principal = Principal("alice", "acme", frozenset({"chat"}))
            action = Action("demo.doc", "read")
            hit_on_base = base.ctx.policy.evaluate(principal, action).policy_name
            leaked = any(
                other.ctx.policy.evaluate(principal, action).policy_name == "require_scope"
                for other in others
            )
            checks.append(
                {
                    "container": "policy",
                    "how": "基准加 RequireScope(admin)，看其余是否命中同名规则",
                    # 同时要求基准真的命中：否则「其余没命中」可能只是规则压根没生效
                    "isolated": hit_on_base == "require_scope" and not leaked,
                }
            )

            base.ctx.task_queue.submit({"task": "iso"})
            checks.append(
                {
                    "container": "task_queue",
                    "how": "基准入队一次，其余读 depth()",
                    # depth 是方法：写成属性比较会恒为 False（不报错，只是永远判没隔离）
                    "isolated": base.ctx.task_queue.depth() == 1
                    and all(other.ctx.task_queue.depth() == 0 for other in others),
                }
            )

            base.ctx.model_cache["iso-key"] = "A"
            checks.append(
                {
                    "container": "model_cache",
                    "how": "基准写 iso-key，其余查在不在",
                    "isolated": not any("iso-key" in other.ctx.model_cache for other in others),
                }
            )

            base.ctx.modules.register(
                ModuleManifest(
                    id="iso.sample",
                    version="0.1.0",
                    # abi 取自内核常量而不是写死字符串：内核升 ABI 时这里不会静默过期
                    abi=f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}",
                )
            )
            checks.append(
                {
                    "container": "modules",
                    "how": "基准注册 iso.sample，其余数 all_manifests()",
                    "isolated": all(
                        all(
                            manifest.id != "iso.sample"
                            for manifest in other.ctx.modules.all_manifests()
                        )
                        for other in others
                    ),
                }
            )
        finally:
            for app in apps:
                app.shutdown()

        return Response.json(
            {
                # 六项全过才算隔离：部分隔离等于没隔离
                "isolated": all(check["isolated"] for check in checks),
                "app_count": count,
                "apps": [app.ctx.app_id for app in apps],
                "checks": checks,
                "note": "六类容器逐项验证：在基准实例上做一次操作，读其余实例是否看见",
            }
        )

    def kernel_app_factory(request: Request) -> Response:
        """create_app → startup → shutdown，外加两条拒绝路径。

        生命周期最容易错的地方不是「能不能起来」，而是**起来之后能不能再起**：
        已 shutdown 的 app 再次 startup 必须被拒，否则会拿着半拆的容器继续跑。
        """
        _principal_of(request)
        _record(meter, request, ok=True)
        payload = _as_object(request.json())
        app_name = str(payload.get("app_name") or "demo-factory").strip() or "demo-factory"

        steps: list[dict[str, Any]] = []
        app = create_app(Settings(app_name=app_name, env="test"))
        steps.append({"step": "create", "state": "created", "app_id": app.ctx.app_id})
        app.startup()
        steps.append(
            {
                "step": "startup",
                "state": "running",
                "tools": len(app.ctx.tool_registry.names()),
            }
        )
        app.shutdown()
        steps.append({"step": "shutdown", "state": "stopped"})

        restart_rejected = False
        try:
            app.startup()
        except Exception as exc:
            restart_rejected = True
            steps.append(
                {"step": "restart", "state": "rejected", "error": f"{type(exc).__name__}: {exc}"}
            )
        else:  # pragma: no cover - 真出现说明状态机漏了
            steps.append({"step": "restart", "state": "unexpected-ok"})
            app.shutdown()

        settings_invalid_rejected = False
        try:
            create_app(Settings(app_name="", env="test")).startup()
        except Exception as exc:
            settings_invalid_rejected = True
            steps.append(
                {
                    "step": "invalid-settings",
                    "state": "rejected",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
        else:  # pragma: no cover
            steps.append({"step": "invalid-settings", "state": "unexpected-ok"})

        return Response.json(
            {
                "app_id": steps[0]["app_id"],
                "app_name": app_name,
                "steps": steps,
                "restart_rejected": restart_rejected,
                "settings_invalid_rejected": settings_invalid_rejected,
                "note": "不启端口、不连库、不读环境变量——进程级资源由宿主负责",
            }
        )

    def agent_tool_schema(request: Request) -> Response:
        """@tool 生成的 JSON Schema，以及它对非法参数的拒绝。

        这个能力平时只在出错时才被想起（「模型传了个字符串给我，怎么没拦住」）。
        面板把两条路径并排：Schema 长什么样、同一组参数改成字符串后被哪条规则挡住。
        """
        _principal_of(request)
        _record(meter, request, ok=True)
        payload = _as_object(request.json())
        text = str(payload.get("text") or "hi")
        try:
            times = int(payload.get("times") if payload.get("times") is not None else 2)
        except (TypeError, ValueError):
            raise _BadRequest(f"times 必须是整数，当前为 {payload.get('times')!r}") from None

        @tool(id="module:demo.echo")
        def echo(text: str, times: int = 1) -> list[str]:
            """原样回显。"""
            return [text] * times

        accepted = validate_arguments(echo, {"text": text, "times": times})
        rejected = ""
        try:
            # 同一个数值改成字符串：SDK 不做隐式类型转换，必须拒
            validate_arguments(echo, {"text": text, "times": str(times)})
        except Exception as exc:
            rejected = f"{type(exc).__name__}: {exc}"

        return Response.json(
            {
                "schema": echo.schema(),
                "accepted": accepted,
                "rejected": rejected,
                "rejected_ok": bool(rejected),
                "note": "不做隐式类型转换：同一数值改成字符串后按 Schema 直接拒",
            }
        )

    async def sandboxes_capabilities(request: Request) -> Response:
        """各沙箱实现**实际**防住了什么。

        换实现之后这是上层唯一的依据：四个实现的 ``execute()`` 签名一模一样，
        但子进程做不到网络隔离、macOS 连内存上限都设不上。只报「配了沙箱」
        等于让调用方去猜。
        """
        _record(meter, request, ok=True)
        payload: list[dict[str, Any]] = []
        for name in sandboxes.names():
            caps = sandboxes.resolve(name).capabilities()
            # 能力矩阵只说"这个实现能防什么"，不说"现在能不能用"。两者都要给：
            # 前者是设计事实，后者是环境事实（守护进程没起时能力矩阵照样是真的）
            probe = await sandboxes.probe(name)
            payload.append(
                {
                    "name": name,
                    "isolation": str(caps.isolation),
                    "summary": caps.summary(),
                    "registered": True,
                    "available": probe.available,
                    "unavailable_reason": probe.detail if not probe.available else "",
                    "enforced": {
                        "cpu_seconds": caps.cpu_seconds,
                        "wall_seconds": caps.wall_seconds,
                        "memory_bytes": caps.memory_bytes,
                        "max_output_bytes": caps.max_output_bytes,
                        "max_file_bytes": caps.max_file_bytes,
                        "max_processes": caps.max_processes,
                        "network_isolated": caps.network_isolated,
                        "filesystem_isolated": caps.filesystem_isolated,
                    },
                    "notes": list(caps.notes),
                }
            )

        # 候选后端：只在被点名时临时构造并探测，**不注册**——否则它们会出现在
        # "可用实现"列表里，而宿主可能根本没打算启用容器。
        wanted = str(request.query.get("candidates") or "").strip()
        for name in (item.strip() for item in wanted.split(",") if item.strip()):
            try:
                candidate = _candidate_sandbox(name)
            except (SandboxError, ValueError) as exc:
                payload.append(
                    {
                        "name": name,
                        "isolation": "unknown",
                        "summary": "",
                        "registered": False,
                        "available": False,
                        "unavailable_reason": str(exc),
                        "enforced": {},
                        "notes": [],
                    }
                )
                continue
            probe = await sandboxes.probe_candidate(candidate)
            caps = candidate.capabilities()
            payload.append(
                {
                    "name": name,
                    "isolation": str(caps.isolation),
                    "summary": caps.summary(),
                    "registered": False,
                    "available": probe.available,
                    "unavailable_reason": probe.detail if not probe.available else "",
                    "enforced": {
                        "cpu_seconds": caps.cpu_seconds,
                        "wall_seconds": caps.wall_seconds,
                        "memory_bytes": caps.memory_bytes,
                        "max_output_bytes": caps.max_output_bytes,
                        "max_file_bytes": caps.max_file_bytes,
                        "max_processes": caps.max_processes,
                        "network_isolated": caps.network_isolated,
                        "filesystem_isolated": caps.filesystem_isolated,
                    },
                    "notes": list(caps.notes),
                }
            )
        return Response.json({"sandboxes": payload})

    async def sandbox_probe(request: Request) -> Response:
        """实测一次跨进程：subprocess 把 demo.echo 搬到另一个进程里跑。"""
        _record(meter, request, ok=True)
        sandbox = sandboxes.resolve("subprocess")
        started = time.perf_counter()
        try:
            result = await sandbox.execute(demo_echo, {"text": "从另一个进程回来"})
        except SandboxError as exc:
            return Response.json(
                {"sandbox": sandbox.name, "ok": False, "error": f"沙箱拒绝执行：{exc}"}
            )
        return Response.json(
            {
                "sandbox": sandbox.name,
                "ok": result.ok,
                "value": result.value,
                "error": result.error,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            }
        )

    # ======================================================================
    # 补齐的 6 项：库内 API 的端点
    #
    # 这几项没有 gateway 路由，但面板本来就不是「只能调 gateway」——它要的是
    # 「能力真的跑过一次」。所以每个端点都在里面把 SDK 的实现真调一遍，
    # 唯一被替换的外部依赖（授权服务器的 HTTP 一跳）在响应里如实标出。
    # ======================================================================

    # 默认策略刻意混了四种形态：精确域名+端口、子域通配、CIDR、以及一个
    # 不会被命中的外部域名。面板上一眼就能看出「哪种写法生效了」。
    _EGRESS_DEMO_POLICY = {
        "allow": [
            {"host": "api.openai.com", "port": 443},
            {"host": "*.npmjs.org"},
            {"host": "10.0.0.0/8"},
        ],
        "allow_dns": True,
    }
    _EGRESS_DEMO_TARGETS = [
        {"host": "api.openai.com", "port": 443},
        {"host": "api.openai.com", "port": 80},
        {"host": "registry.npmjs.org", "port": 443},
        {"host": "evil.example.com", "port": 443},
        {"host": "10.1.2.3", "port": 5432},
    ]

    def sandbox_egress(request: Request) -> Response:
        """真跑 ``EgressPolicy``：白名单命中 / 未命中 / 通配 / CIDR / 空策略 fail-closed。"""
        payload = _as_object(request.json())
        spec = payload.get("policy") or _EGRESS_DEMO_POLICY
        try:
            policy = EgressPolicy.from_mapping(spec)
        except ValueError as exc:
            # from_mapping 不允许静默忽略坏条目：写错的白名单必须当场报错
            raise _BadRequest(f"策略格式不对：{exc}") from exc

        targets = payload.get("targets") or _EGRESS_DEMO_TARGETS
        if not isinstance(targets, list) or not targets:
            raise _BadRequest("targets 必须是非空列表")

        checked = []
        for item in targets:
            if not isinstance(item, Mapping):
                raise _BadRequest("targets 里每项必须是 {host, port} 对象")
            host = str(item.get("host") or "").strip()
            port = item.get("port")
            if not host:
                raise _BadRequest("targets 里每项都要有 host")
            denied: str | None = None
            try:
                policy.require(host, port)
            except EgressDenied as exc:
                denied = str(exc)
            checked.append(
                {
                    "host": host,
                    "port": port,
                    "allowed": policy.allows(host, port),
                    "require_error": denied,
                }
            )

        # 空策略恒为拒绝——这是「安全默认值」的全部意义，值得单列出来看
        empty = EgressPolicy.deny_all()
        _record(meter, request, ok=True)
        return Response.json(
            {
                "policy": policy.to_mapping(),
                "is_empty": policy.is_empty,
                "checked": checked,
                "deny_all_probe": {
                    "host": "api.openai.com",
                    "allowed": empty.allows("api.openai.com", 443),
                },
            }
        )

    _EMBED_DEMO_TEXTS = ["模型网关", "model gateway", "数据库迁移"]

    def _cosine(left: list[float], right: list[float]) -> float:
        dot = sum(a * b for a, b in zip(left, right))
        norm_left = sum(a * a for a in left) ** 0.5
        norm_right = sum(b * b for b in right) ** 0.5
        if not norm_left or not norm_right:
            return 0.0
        return dot / (norm_left * norm_right)

    async def knowledge_embedding(request: Request) -> Response:
        """同一批文本两种 provider 的可观测差异：词面 vs 语义。

        **不代用户调外部**：面板一旦依赖某个 key，就变成「没 key 跑不了」。
        所以这里真跑标准库实现拿相似度，同时对真语义实现跑它的两条构造期
        校验——那正是使用者最常踩的两脚坑。
        """
        payload = _as_object(request.json())
        raw_texts = payload.get("texts") or _EMBED_DEMO_TEXTS
        if not isinstance(raw_texts, list) or len(raw_texts) < 2:
            raise _BadRequest("texts 至少给两条，否则没法排相似度")
        texts = [str(item) for item in raw_texts]

        hashing = HashingEmbedding(dim=256)
        vectors = await hashing.aembed(texts)
        pairs = [
            {
                "left": texts[i],
                "right": texts[j],
                "cosine": round(_cosine(vectors[i], vectors[j]), 4),
            }
            for i in range(len(texts))
            for j in range(i + 1, len(texts))
        ]

        probes = []
        for label, kwargs in (
            ("缺 api_key", {"api_key": ""}),
            ("未知模型且未给 dim", {"api_key": "sk-demo", "model": "mystery-model"}),
        ):
            try:
                OpenAICompatEmbedding(**kwargs)
                probes.append({"case": label, "ok": True, "error": None})
            except EmbeddingError as exc:
                probes.append({"case": label, "ok": False, "error": str(exc)})

        _record(meter, request, ok=True)
        return Response.json(
            {
                "texts": texts,
                "hashing": {
                    "impl": "HashingEmbedding",
                    "dim": hashing.dim,
                    "is_semantic": False,
                    "pairs": pairs,
                },
                "openai_compat": {
                    "impl": "OpenAICompatEmbedding",
                    "is_semantic": True,
                    "note": "真语义需要真实 key，面板不代调；这里验证构造期校验",
                    "probes": probes,
                },
            }
        )

    _HYBRID_DEMO_DOCS = [
        ("d0", "模型网关负责在多个供应商之间做路由与限流"),
        ("d1", "model gateway routes traffic across providers"),
        ("d2", "知识库把文档切块后写入向量索引"),
        ("d3", "数据库迁移脚本必须先备份再执行"),
    ]

    async def knowledge_hybrid(request: Request) -> Response:
        """真跑两路召回（BM25 与余弦），再用 RRF 只合并名次。"""
        payload = _as_object(request.json())
        query = str(payload.get("query") or "模型网关限流").strip()
        if not query:
            raise _BadRequest("查询不能为空：空查询几乎一定是拼参数出了 bug")

        raw_docs = payload.get("docs")
        docs = (
            [(f"d{index}", str(text)) for index, text in enumerate(raw_docs)]
            if isinstance(raw_docs, list) and raw_docs
            else _HYBRID_DEMO_DOCS
        )
        text_of = dict(docs)

        # 路 1：BM25（IDF + 长度归一），只在词面命中时给分
        keyword = BM25Index()
        for doc_id, text in docs:
            keyword.add(doc_id, text)
        keyword_rank = keyword.search(query, top_k=len(docs))

        # 路 2：向量余弦。实现是词面级的（只用标准库），但排序算法与 BM25 完全不同，
        # 两路名次天然会不一致——RRF 的必要性就这么看出来了。
        embeddings = HashingEmbedding(dim=256)
        query_vector = (await embeddings.aembed([query]))[0]
        doc_vectors = await embeddings.aembed([text for _, text in docs])
        vector_rank = sorted(
            (
                (doc_id, _cosine(query_vector, vector))
                for (doc_id, _), vector in zip(docs, doc_vectors)
            ),
            key=lambda item: item[1],
            reverse=True,
        )

        keyword_ids = [doc_id for doc_id, _ in keyword_rank]
        vector_ids = [doc_id for doc_id, _ in vector_rank]
        fused = rrf_fuse([keyword_ids, vector_ids])
        fused_order = sorted(fused.items(), key=lambda pair: pair[1], reverse=True)

        _record(meter, request, ok=True)
        return Response.json(
            {
                "query": query,
                "keyword_channel": {
                    "size": keyword.size,
                    "rank": [
                        {"id": doc_id, "score": round(score, 4)}
                        for doc_id, score in keyword_rank
                    ],
                },
                "vector_channel": {
                    "rank": [
                        {"id": doc_id, "cosine": round(score, 4)}
                        for doc_id, score in vector_rank
                    ],
                },
                "fused": [
                    {"id": doc_id, "rrf": round(score, 6), "text": text_of.get(doc_id, "")}
                    for doc_id, score in fused_order
                ],
                "order_changed": keyword_ids != [doc_id for doc_id, _ in fused_order],
                "note": (
                    "HybridRetriever 就是这两路 + rrf_fuse 的组装器；"
                    "这里把三步拆开，便于看见名次怎么变"
                ),
            }
        )

    async def memory_ttl(request: Request) -> Response:
        """真跑 TTL：写入 → 立刻可见 → 过期不可见 → purge 才真删。

        「不可见」与「已删除」分开是为了排查时能对上账：一次读取顺带删数据，
        事后就分不清「它本来就不存在」还是「刚刚被清掉了」。
        """
        payload = _as_object(request.json())
        try:
            ttl = float(payload.get("ttl") or 1.0)
        except (TypeError, ValueError) as exc:
            raise _BadRequest("ttl 必须是数字（秒）") from exc
        if ttl <= 0:
            raise _BadRequest("ttl 必须为正数：0 或负数会让条目写入即过期")
        wait = float(payload.get("wait") or max(1.2, ttl + 0.3))

        # 独立的 scope，不与面板上其他记忆面板共享数据
        scope = MemoryScope("user", f"ttl-demo-{uuid.uuid4().hex[:8]}")
        kind, key = "demo", "draft"
        entry = await memory.put(
            scope, kind, key, {"v": 1}, text="带 TTL 的记忆", ttl=ttl
        )

        visible_now = memory.get(scope, kind, key) is not None
        items_before = len(memory.items(scope))
        await asyncio.sleep(wait)
        visible_after = memory.get(scope, kind, key) is not None
        items_after_expiry = len(memory.items(scope))
        purged = memory.purge_expired(scope)
        items_after_purge = len(memory.items(scope))

        _record(meter, request, ok=True)
        return Response.json(
            {
                "scope": {"type": scope.type, "id": scope.id},
                "ttl_seconds": ttl,
                "expires_at": entry.expires_at.isoformat() if entry.expires_at else None,
                "visible_now": visible_now,
                "items_before": items_before,
                "waited_seconds": round(wait, 2),
                "visible_after_expiry": visible_after,
                "items_after_expiry": items_after_expiry,
                "purged": purged,
                "items_after_purge": items_after_purge,
                "note": "过期后 items 也不再返回它，但记录仍在库里；purge_expired 才物理删",
            }
        )

    def agent_trace_sink(request: Request) -> Response:
        """真跑一次两节点图，让 ``TracingSink`` 把引擎事件配成 span 树。"""
        tracer = Tracer(app_id="demo.trace")
        sink = TracingSink(tracer)

        registry = NodeRegistry(app_id="demo.trace")

        def plan_node(config: Any, state: Any) -> dict[str, Any]:
            return {"plan": ["查文档", "写摘要"]}

        def write_node(config: Any, state: Any) -> dict[str, Any]:
            return {"draft": "摘要草稿"}

        registry.register(NodeDecl(type="plan", versions=(1,)), plan_node)
        registry.register(NodeDecl(type="write", versions=(1,)), write_node)
        graph = GraphSpec(
            id="demo-trace",
            nodes=(
                NodeSpec(id="plan", type="plan"),
                NodeSpec(id="write", type="write"),
            ),
            edges=(EdgeSpec(source="plan", target="write", router=None),),
            entry="plan",
        )
        engine = Engine(graph, registry, RouterRegistry())
        run_id = f"trace-{uuid.uuid4().hex[:8]}"
        result = engine.run(run_id=run_id, on_event=sink)

        spans = [
            {
                "name": span.name,
                "span_id": span.span_id,
                "parent_span_id": span.parent_span_id,
                "status": span.status,
                "duration_ms": round(span.duration * 1000, 2),
            }
            for span in tracer.spans()
        ]
        _record(meter, request, ok=True)
        return Response.json(
            {
                "run_id": run_id,
                "status": result.status,
                "path": list(result.path),
                "state": dict(result.state),
                "spans": spans,
                "open_spans": sink.open_spans,
                "orphan_ends": sink.orphan_ends,
                "closed_spans": sink.closed_spans,
                "note": "引擎一行未改：TracingSink 是 EventSink 实现，不注入时零开销",
            }
        )

    def agent_engine_events(request: Request) -> Response:
        """真跑一张两节点图，节点里 ``emit`` 业务事件，并逐条证明 emit 的语义。

        为什么一次要给足四个结论：「有 sink 时能发」是最容易验的一条，真正会踩的是
        另外三件——没有 sink 时是 -1 还是报错、sink 自己抛异常会不会连累业务、
        执行结束后上下文有没有复位。这三件都不报错，只表现为「事件时有时无」
        和「下一个请求收到上一个请求的事件」。
        """
        received: list[tuple[str, Mapping[str, Any]]] = []

        def sink(event_type: str, payload: Mapping[str, Any], checkpoint: Any = None) -> int:
            received.append((event_type, dict(payload)))
            return len(received)

        offsets: list[int] = []

        def plan_node(config: Any, state: Any) -> dict[str, Any]:
            offsets.append(
                emit("tool_started", {"tool": "search_docs", "args": {"q": "退款政策"}})
            )
            return {"plan": ["查文档"]}

        def write_node(config: Any, state: Any) -> dict[str, Any]:
            offsets.append(emit("llm_call", {"model": "demo-model", "tokens": 42}))
            return {"draft": "退款政策摘要"}

        registry = NodeRegistry(app_id="demo.events")
        registry.register(NodeDecl(type="plan", versions=(1,)), plan_node)
        registry.register(NodeDecl(type="write", versions=(1,)), write_node)
        graph = GraphSpec(
            id="demo-events",
            nodes=(
                NodeSpec(id="plan", type="plan"),
                NodeSpec(id="write", type="write"),
            ),
            edges=(EdgeSpec(source="plan", target="write", router=None),),
            entry="plan",
        )
        run_id = f"events-{uuid.uuid4().hex[:8]}"
        result = Engine(graph, registry, RouterRegistry()).run(run_id=run_id, on_event=sink)
        # 第一轮：有 sink，节点里 emit 拿到的是 sink 给的 offset
        with_sink_offsets = list(offsets)

        # 没有 sink：返回 -1 而不是抛错；业务不受影响（没人听，所以只是没人听）
        no_sink_offset = emit("tool_started", {"tool": "nobody_listens"})

        # sink 自己炸了：只该影响事件通道，不该影响业务
        def explosive(event_type: str, payload: Mapping[str, Any], checkpoint: Any = None) -> int:
            raise RuntimeError("演示：观察者故障")

        with event_scope(explosive):
            boom_offset = emit("tool_started", {"tool": "boom"})
        # 同一张图在「观察者故障」之后照常跑完第二轮；这一轮不给 on_event，
        # 节点里同样的 emit 拿到 -1 —— 两轮的差值就是「有没有 sink」的全部区别
        second = Engine(graph, registry, RouterRegistry()).run(run_id=f"{run_id}-2")
        without_sink_offsets = offsets[len(with_sink_offsets) :]

        # 执行结束后上下文必须复位，否则 sink 会泄给下一个请求
        after_run_sink_is_none = current_event_sink() is None

        # 宿主自己跑循环（不经引擎）：手工包一层，节点与工具同样能发
        manual: list[str] = []

        def manual_sink(event_type: str, payload: Mapping[str, Any], checkpoint: Any = None) -> int:
            manual.append(event_type)
            return len(manual)

        with event_scope(manual_sink):
            emit("view", {"page": "settings"})

        engine_types = set(EVENT_TYPES)
        _record(meter, request, ok=True)
        return Response.json(
            {
                "run_id": run_id,
                "status": result.status,
                "engine_events": [t for t, _ in received if t in engine_types],
                "business_events": [
                    {"type": t, "payload": p} for t, p in received if t not in engine_types
                ],
                "offsets": with_sink_offsets,
                "without_sink_offsets": without_sink_offsets,
                "no_sink_offset": no_sink_offset,
                "sink_failure": {
                    "offset": boom_offset,
                    "survived": second.status == "done",
                    "error": "RuntimeError: 演示：观察者故障",
                },
                "after_run_sink_is_none": after_run_sink_is_none,
                "manual_scope_types": manual,
                "note": "emit 与引擎内部 _emit 同一条兜底：sink 故障只记日志、返回 -1",
            }
        )

    async def agent_engine_async(request: Request) -> Response:
        """同一张图、同一个 async 节点函数，分别交给 AsyncEngine 与同步 Engine。

        为什么要连「同步引擎跑异步节点」也跑一遍：它**不报错**。同步引擎拿到的是
        一个协程对象，当成节点返回值继续往下走，下游只能算出一个错答案，唯一的
        信号是一条 ``RuntimeWarning: coroutine ... was never awaited``。这类静默
        失败只有把两条路径并排放才能看出来。
        """
        awaited: list[float] = []

        async def fetch_node(config: Any, state: Any) -> dict[str, Any]:
            started = time.perf_counter()
            await asyncio.sleep(0.05)  # 真实的 await：没 await 过就看不到这 50ms
            awaited.append(round(time.perf_counter() - started, 3))
            return {"docs": ["退款政策", "发票规则"]}

        def render_node(config: Any, state: Any) -> dict[str, Any]:
            return {"answer": f"共 {len(state.get('docs', []) or [])} 条"}

        registry = NodeRegistry(app_id="demo.async")
        registry.register(NodeDecl(type="fetch", versions=(1,)), fetch_node)
        registry.register(NodeDecl(type="render", versions=(1,)), render_node)
        graph = GraphSpec(
            id="demo-async",
            nodes=(
                NodeSpec(id="fetch", type="fetch"),
                NodeSpec(id="render", type="render"),
            ),
            edges=(EdgeSpec(source="fetch", target="render", router=None),),
            entry="fetch",
        )

        started = time.perf_counter()
        async_result = await AsyncEngine(graph, registry, RouterRegistry()).arun(run_id="async-ok")
        async_elapsed = round(time.perf_counter() - started, 3)

        # 同步引擎跑同一张图：状态是 done，但结果是错的——节点返回的协程没人 await
        sync_engine = Engine(graph, registry, RouterRegistry())
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            sync_result = sync_engine.run(run_id="sync-bad")
            # 「协程从未被 await」这条警告是 GC 时发的，不主动收一次就可能在
            # 这时候还没出现——那样面板上就看不到唯一的信号了
            gc.collect()
        warnings_seen = [str(item.message) for item in caught]

        _record(meter, request, ok=True)
        return Response.json(
            {
                "graph": {"id": graph.id, "nodes": 2},
                "async": {
                    "status": async_result.status,
                    "state": _jsonable_state(async_result.state),
                    "elapsed_s": async_elapsed,
                    "awaited_s": awaited,
                    "engine": "AsyncEngine.arun()",
                },
                "sync": {
                    "status": sync_result.status,
                    "state": _jsonable_state(sync_result.state),
                    "engine": "Engine.run()",
                    "warnings": warnings_seen,
                    "silently_wrong": "answer" not in sync_result.state
                    or sync_result.state.get("answer") != async_result.state.get("answer"),
                },
                "note": "异步节点只有 AsyncEngine 会 await；同步引擎不报错但算错，唯一信号是 RuntimeWarning",
            }
        )

    def agent_engine_runtime(request: Request) -> Response:
        """真跑一张图：节点从 runtime 里取外部依赖，并证明它不进 state。

        runtime 是**每次运行**的外部依赖（数据库连接、会话对象、取消句柄）——
        放进 state 第一次落检查点就会失败，即便能序列化，恢复出来的也是上一条
        进程的连接。所以它走上下文，节点用 ``runtime_get`` 取。
        """
        class FakeDB:
            """不可序列化的外部依赖。演示用它替换真实连接。"""

            def __init__(self) -> None:
                self.queries: list[str] = []

            def find(self, key: str) -> list[dict[str, Any]]:
                self.queries.append(key)
                return [{"title": "退款政策", "version": 3}]

        db = FakeDB()

        def lookup_node(config: Any, state: Any) -> dict[str, Any]:
            handle = runtime_get("db")
            if handle is None:
                # 缺省是 None 而不是抛错：节点自己决定缺了怎么办
                return {"rows": [], "db_present": False}
            return {"rows": handle.find(config.get("key") or "退款"), "db_present": True}

        def context_node(config: Any, state: Any) -> dict[str, Any]:
            # 对照：config 是构造期定型、每次运行都一样的
            return {
                "config_key": config.get("key"),
                "session_from_runtime": runtime_get("session_id"),
                "missing_is_none": runtime_get("nope") is None,
            }

        registry = NodeRegistry(app_id="demo.runtime")
        registry.register(NodeDecl(type="lookup", versions=(1,)), lookup_node)
        registry.register(NodeDecl(type="ctx", versions=(1,)), context_node)
        graph = GraphSpec(
            id="demo-runtime",
            nodes=(
                NodeSpec(id="lookup", type="lookup", config={"key": "发票"}),
                NodeSpec(id="ctx", type="ctx", config={"key": "发票"}),
            ),
            edges=(EdgeSpec(source="lookup", target="ctx", router=None),),
            entry="lookup",
        )
        engine = Engine(graph, registry, RouterRegistry())

        # 带 runtime：节点取到真依赖
        with_run = engine.run(run_id="runtime-with", runtime={"db": db, "session_id": "s-42"})
        # 不带 runtime：同一个节点函数照样跑，但拿到的是缺省值
        without_run = engine.run(run_id="runtime-without")

        # 检查点里只存 state，runtime 不在其中——这也是「恢复时必须重传 runtime」的原因
        checkpoint_store = MemoryCheckpointStore()
        tracing_engine = Engine(
            graph,
            registry,
            RouterRegistry(),
            checkpoints=checkpoint_store,
            interrupts=MemoryInterruptStore(),
            thread_id="runtime-ckpt",
            node_checkpoints=True,
        )
        tracing_engine.run(
            run_id="runtime-ckpt", runtime={"db": FakeDB(), "session_id": "s-42"}
        )
        history = checkpoint_store.history("runtime-ckpt")
        checkpoint_keys = sorted({key for item in history for key in item.state})

        _record(meter, request, ok=True)
        return Response.json(
            {
                "graph": {"id": graph.id, "nodes": 2},
                "with_runtime": {
                    "status": with_run.status,
                    "state": _jsonable_state(with_run.state),
                    "db_queries": db.queries,
                },
                "without_runtime": {
                    "status": without_run.status,
                    "state": _jsonable_state(without_run.state),
                },
                "checkpoint": {
                    "thread_id": "runtime-ckpt",
                    "versions": [item.version for item in history],
                    "state_keys": checkpoint_keys,
                    "runtime_keys_present": sorted(
                        key for key in ("db", "session_id") if key in checkpoint_keys
                    ),
                },
                "note": "runtime 进上下文不进 state；恢复时要重新传——检查点里只有 state 的键",
            }
        )

    async def agent_engine_checkpoint(request: Request) -> Response:
        """AsyncEngine + 异步检查点存储：什么时候写、以及同步 store 为什么构造期就被拒。

        异步宿主（SQLAlchemy async engine 那类）的库访问是 ``await`` 的。同步 store
        塞进 ``AsyncEngine`` 会在 ``await`` 里做同步 IO——单机看不出问题，多会话
        并发时表现为「一个慢查询卡住所有对话」。所以 AsyncEngine 只收异步 store，
        类型不对在构造期报错，不在运行期判。
        """
        async def load_node(config: Any, state: Any) -> dict[str, Any]:
            await asyncio.sleep(0.01)
            return {"loaded": ["doc-1", "doc-2"]}

        def merge_node(config: Any, state: Any) -> dict[str, Any]:
            return {"merged": len(state.get("loaded", []))}

        registry = NodeRegistry(app_id="demo.async-ckpt")
        registry.register(NodeDecl(type="load", versions=(1,)), load_node)
        registry.register(NodeDecl(type="merge", versions=(1,)), merge_node)
        graph = GraphSpec(
            id="demo-async-ckpt",
            nodes=(
                NodeSpec(id="load", type="load"),
                NodeSpec(id="merge", type="merge"),
            ),
            edges=(EdgeSpec(source="load", target="merge", router=None),),
            entry="load",
        )

        store = AsyncMemoryCheckpointStore()
        interrupts = AsyncMemoryInterruptStore()
        engine = AsyncEngine(
            graph,
            registry,
            RouterRegistry(),
            checkpoints=store,
            interrupts=interrupts,
            thread_id="ckpt-on",
            node_checkpoints=True,
        )
        result = await engine.arun(run_id="ckpt-on")
        versions = [item.version for item in store.history("ckpt-on")]
        latest_version = (await store.latest("ckpt-on")).version

        # 默认不写节点检查点：node_checkpoints 关着时历史为空
        plain_store = AsyncMemoryCheckpointStore()
        plain_engine = AsyncEngine(
            graph,
            registry,
            RouterRegistry(),
            checkpoints=plain_store,
            interrupts=AsyncMemoryInterruptStore(),
            thread_id="ckpt-off",
        )
        await plain_engine.arun(run_id="ckpt-off")
        plain_versions = [item.version for item in plain_store.history("ckpt-off")]

        # 同步 store 进 AsyncEngine：构造期就报错
        try:
            AsyncEngine(
                graph,
                registry,
                RouterRegistry(),
                checkpoints=MemoryCheckpointStore(),
                interrupts=MemoryInterruptStore(),
            )
            sync_rejected = None
        except EngineError as exc:
            sync_rejected = str(exc)

        _record(meter, request, ok=True)
        return Response.json(
            {
                "graph": {"id": graph.id, "nodes": 2},
                "status": result.status,
                "state": _jsonable_state(result.state),
                "store": {
                    "table": store.table,
                    "interrupts_table": interrupts.table,
                    "versions": versions,
                    "latest_version": latest_version,
                    "history_count": len(versions),
                },
                "node_checkpoints_off": {"versions": plain_versions},
                "sync_store_rejected": sync_rejected,
                "note": "AsyncEngine 只收异步 store：同步的构造期报 EngineError，不在运行期判",
            }
        )

    def agent_tool_tiering(request: Request) -> Response:
        """真跑 ``apply_tiers``：工具清单从「全量 schema」变成「常驻完整 + 延迟空壳」。

        为什么值得单独做个面板：分层省的是**每一轮**都重发的 ``input_schema``。
        它不改变行为、也不报错，只表现为「账单变便宜了」或者「模型忽然开始查工具
        定义」——两种都不容易和分层这件事挂上钩。这里把三件事一次摆出来：
        谁被降级了、清单小了百分之几、以及把上一次的输出再传一遍会不会变形。
        """
        @tool(id="builtin.read_file", description="读文件内容。支持指定编码与行号区间，返回原文与行数。")
        def read_file(path: str, encoding: str = "utf-8", start: int = 0, end: int = -1) -> str:
            return ""

        @tool(id="builtin.write_file", description="写文件。支持追加、指定编码与原子替换。")
        def write_file(path: str, content: str, append: bool = False, encoding: str = "utf-8") -> str:
            return ""

        @tool(id="docs.search", description="在知识库里检索。BM25 与向量两路召回，可指定 top_k 与最小分数。")
        def search(query: str, top_k: int = 5, min_score: float = 0.0) -> str:
            return ""

        @tool(id="billing.refund", description="发起退款。需要订单号、金额与原因，会走审批。")
        def refund(order_id: str, amount: float, reason: str, notify: bool = True) -> str:
            return ""

        @tool(id="crm.upsert_contact", description="新建或更新客户联系人。字段较多，包含来源与标签。")
        def upsert_contact(email: str, name: str, phone: str = "", source: str = "manual", tag: str = "") -> str:
            return ""

        @tool(id="ops.restart", description="重启一个服务实例。危险动作，需审批与审计。")
        def restart(service: str, reason: str, dry_run: bool = True) -> str:
            return ""

        specs = [read_file, write_file, search, refund, upsert_contact, restart]
        policy = AlwaysOnPolicy(always_on=frozenset({"builtin.read_file", "builtin.write_file"}))

        full = [spec.schema() for spec in specs]
        tiered, deferred = apply_tiers(specs, policy=policy)
        clean = strip_internal(tiered)
        # 幂等：把上一次的输出再喂回去，结果应当逐字相同
        again, _ = apply_tiers(list(tiered), policy=policy)
        idempotent = json.dumps(strip_internal(again), ensure_ascii=False) == json.dumps(
            clean, ensure_ascii=False
        )
        # 激活：被检索过的工具升级回完整 schema
        activated, _ = apply_tiers(specs, policy=policy, activated=["docs.search"])
        activated_desc = next(
            item["description"] for item in strip_internal(activated) if item["name"] == "docs__search"
        )

        before = len(json.dumps(full, ensure_ascii=False))
        after = len(json.dumps(clean, ensure_ascii=False))
        _record(meter, request, ok=True)
        return Response.json(
            {
                "tools": [
                    {
                        "name": item["name"],
                        "deferred": bool(item.get("_deferred")),
                        "has_full_schema": bool((item.get("parameters") or {}).get("properties")),
                        "description": item["description"],
                    }
                    for item in tiered
                ],
                "deferred_names": deferred,
                "resident_count": len(tiered) - len(deferred),
                "deferred_count": len(deferred),
                "payload_chars": {"before": before, "after": after},
                "saved_pct": round((1 - after / before) * 100, 1) if before else 0.0,
                "idempotent": idempotent,
                "activated_description": activated_desc,
                "note": "延迟工具不从 tools 数组里消失，只把 input_schema 换成空壳——名字还在，参数不占体积",
            }
        )

    async def agent_tool_from_schema(request: Request) -> Response:
        """手写 Schema 的工具怎么接进来——以及为什么没法靠函数签名推导。

        两种「推导不出来」是不同症状，面板要分开给：

        - 注解是裸 ``dict``：构造期直接 ``UnsupportedTypeError``；
        - 注解是 ``dict[str, Any]``：schema 里只有 ``params`` 一个字段，
          模型看不到 ``path`` / ``overwrite``——不报错，但工具等于白给。
        """
        async def handler(params: dict) -> dict[str, Any]:
            return {"ok": True, "got": params}

        async def handler_typed(params: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True, "got": params}

        try:
            ToolSpec.from_function(handler, id="legacy.handler", description="手写注册表里的工具")
            bare_error = None
        except Exception as exc:  # noqa: BLE001 - 演示要如实转出这个错误
            bare_error = f"{type(exc).__name__}: {exc}"

        inferred = ToolSpec.from_function(
            handler_typed, id="legacy.handler", description="手写注册表里的工具"
        )
        explicit = ToolSpec.from_schema(
            handler,
            id="legacy.handler",
            description="手写注册表里的工具",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "目标路径"},
                    "overwrite": {"type": "boolean", "description": "覆盖已有文件"},
                },
                "required": ["path"],
            },
        )

        ok_result = await explicit.ainvoke({"path": "a.py"})
        bad_result = await explicit.ainvoke({"overwrite": True})

        _record(meter, request, ok=True)
        return Response.json(
            {
                "from_function_bare_dict": {"raised": bare_error},
                "from_function_typed_dict": {
                    "parameters": dict(inferred.parameters),
                    "visible_fields": sorted(
                        (inferred.parameters.get("properties") or {}).keys()
                    ),
                },
                "from_schema": {
                    "parameters": dict(explicit.parameters),
                    "visible_fields": sorted(
                        (explicit.parameters.get("properties") or {}).keys()
                    ),
                },
                "invoke": {
                    "ok": {"ok": ok_result.ok, "value": ok_result.value},
                    "bad_args": {"ok": bad_result.ok, "error": bad_result.error},
                },
                "proxied": {
                    "callable": callable(explicit),
                    "name": explicit.__name__,
                    "id": explicit.id,
                    "has_unknown_attr": hasattr(explicit, "nope_not_a_thing"),
                },
                "note": "from_schema 用宿主已有的 JSON Schema 构造，handler 只收一个 params dict 也不必改写签名",
            }
        )

    async def agent_tool_incremental(request: Request) -> Response:
        """真跑一次 SSE：工具参数刚能解析就单独产出一片，不等整个响应写完。

        对大参数工具（``write_file`` 这种），「等流结束再执行」和「参数一完整就执行」
        的感知延迟差一秒以上。演示用注入的 transport 造一段分片流，并记录每个工具
        调用是在**第几个 SSE 事件之后**到达到调用方的。
        """
        state: dict[str, int] = {"sent": 0}

        def fake_transport(body: Mapping[str, Any]) -> Any:
            # 被顶替的只有网络那一跳：SSE 事件的解析、分片拼接、产出时机全走真逻辑
            script: list[dict[str, Any]] = [
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_a",
                                        "function": {
                                            "name": "write_file",
                                            "arguments": '{"path": "a',
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                },
                {"choices": [{"delta": {"content": "准备写文件"}}]},
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "function": {"arguments": '.py", "content": "'},
                                    }
                                ]
                            }
                        }
                    ]
                },
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {"index": 0, "function": {"arguments": 'print(1)"}'}}
                                ]
                            }
                        }
                    ]
                },
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 1,
                                        "id": "call_b",
                                        "function": {
                                            "name": "run_tests",
                                            "arguments": '{"suite": "unit"}',
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                },
                {
                    "choices": [{"delta": {}, "finish_reason": "tool_calls"}],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
                },
            ]
            for item in script:
                state["sent"] += 1
                yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"

        provider = OpenAICompatibleProvider(
            api_key="sk-demo",
            model="demo-model",
            transport=fake_transport,
        )
        arrivals: list[dict[str, Any]] = []
        texts: list[str] = []
        timeline: list[dict[str, Any]] = []
        async for chunk in provider.astream([Message.user("写个文件再跑测试")]):
            if chunk.delta_tool_calls:
                # 每个工具调用单独一片：参数在这里已经是完整 dict
                names = [call.name for call in chunk.delta_tool_calls]
                timeline.append({"kind": "tool_calls", "names": names})
                for call in chunk.delta_tool_calls:
                    arrivals.append({"name": call.name, "arguments": dict(call.arguments)})
            elif chunk.delta_text:
                timeline.append({"kind": "text", "text": chunk.delta_text})
                texts.append(chunk.delta_text)
            else:
                # 末尾那一片：只有 finish_reason / usage，用来标记「流结束了」
                timeline.append({"kind": "tail"})

        # 为什么用「相对 tail 的位置」而不是墙上时间：传输层在独立线程里推进，
        # 线程可能跑在消费方前面，记时间戳会把「生产者走到哪」当成「消费方何时收到」。
        # 而「tool_calls 片出现在 tail 之前」是流本身的事实，与调度无关。
        first_call_at = next(
            (index for index, item in enumerate(timeline) if item["kind"] == "tool_calls"), None
        )
        tail_at = next(
            (index for index, item in enumerate(timeline) if item["kind"] == "tail"), None
        )
        _record(meter, request, ok=True)
        return Response.json(
            {
                "events_total": state["sent"],
                "chunks_total": len(timeline),
                "tool_calls": arrivals,
                "text": "".join(texts),
                "timeline": timeline,
                "early": {
                    "first_call_chunk_index": first_call_at,
                    "tail_chunk_index": tail_at,
                    "before_stream_end": first_call_at is not None
                    and tail_at is not None
                    and first_call_at < tail_at,
                },
                "note": "判据是真能 json.loads：半截参数解析必然失败，所以不必自己数括号",
            }
        )

    async def agent_model_fallback(request: Request) -> Response:
        """多模型回退：主模型失败切备用；不传谓词就永不回退。

        为什么「不传谓词 = 永不回退」要在面板里明确展示：它是刻意的保守默认 ——
        构造出来的实例行为与直接用主模型完全一致 vs 让 SDK 替宿主决定「哪些错值得
        换模型」（限流、超时、内容安全，各家的判定不同），这两件事差着一整个线上事故。
        """
        calls: list[str] = []
        switches: list[dict[str, Any]] = []

        class _Boom(BaseModelProvider):
            def __init__(self, model_id: str, error: Exception) -> None:
                self._model_id = model_id
                self._error = error

            @property
            def model_id(self) -> str:
                return self._model_id

            @property
            def capabilities(self) -> ModelCapabilities:
                return ModelCapabilities(supports_tools=True, supports_audio=True)

            async def _astream(self, messages: Any, *, tools: Any, **options: Any) -> Any:
                calls.append(self._model_id)
                raise self._error
                yield  # pragma: no cover - 让它是生成器函数

        class _Backup(BaseModelProvider):
            def __init__(self, model_id: str, text: str) -> None:
                self._model_id = model_id
                self._text = text

            @property
            def model_id(self) -> str:
                return self._model_id

            @property
            def capabilities(self) -> ModelCapabilities:
                # 备用模型有视觉、没有音频：与主模型恰好互补，用来看「取主模型还是取并集」
                return ModelCapabilities(supports_tools=True, supports_vision=True)

            async def _astream(self, messages: Any, *, tools: Any, **options: Any) -> Any:
                calls.append(self._model_id)
                yield ModelChunk(delta_text=self._text, usage=Usage(3, 2))

        primary = _Boom("vendor-a:big", ModelRateLimitedError("演示：主模型限流"))
        backup = _Backup("vendor-b:small", "备用模型答复")

        provider = FallbackProvider(
            [primary, backup],
            should_fallback=lambda exc: isinstance(exc, ModelRateLimitedError),
            on_fallback=lambda index, model_id, exc: switches.append(
                {"index": index, "model_id": model_id, "error": str(exc)}
            ),
        )
        response = await provider.ainvoke([Message.user("你好")])

        # 不传谓词：同一个 provider 组合，错误原样上浮，不悄悄换模型
        calls_before = len(calls)
        strict = FallbackProvider([primary, backup])
        try:
            await strict.ainvoke([Message.user("你好")])
            strict_raised = None
        except Exception as exc:  # noqa: BLE001 - 演示要如实转出这个错误
            strict_raised = f"{type(exc).__name__}: {exc}"
        strict_calls = calls[calls_before:]

        _record(meter, request, ok=True)
        return Response.json(
            {
                "model_id": provider.model_id,
                "text": response.message.text,
                "calls": calls,
                "switches": switches,
                "capabilities_from_primary": {
                    "supports_tools": provider.capabilities.supports_tools,
                    "supports_audio": provider.capabilities.supports_audio,
                    "supports_vision": provider.capabilities.supports_vision,
                },
                "candidates": len(provider.candidates),
                "without_predicate": {"raised": strict_raised, "calls": strict_calls},
                "note": "capabilities 取主模型不取并集：备用模型有视觉，但主模型没有——并集会骗上层",
            }
        )

    async def agent_model_idle_timeout(request: Request) -> Response:
        """空闲超时与总超时分开：两种都用 ModelTimeoutError，但说的是不同的事。

        一个慢但一直在吐字的模型和一个彻底卡死的模型，症状都是「请求不返回」。
        只看 asyncio.TimeoutError 分不出该重试还是该换模型，所以 SDK 把「连续多久
        没有新数据」与「整个调用用了多久」拆开，并在错误文本里写清是哪一种。
        """
        class _Drip(BaseModelProvider):
            def __init__(self, model_id: str, gaps: list[float]) -> None:
                self._model_id = model_id
                self._gaps = gaps

            @property
            def model_id(self) -> str:
                return self._model_id

            async def _astream(self, messages: Any, *, tools: Any, **options: Any) -> Any:
                for index, gap in enumerate(self._gaps):
                    await asyncio.sleep(gap)
                    yield ModelChunk(delta_text=f"片{index}")

        async def _collect(provider: Any) -> tuple[int, str | None, str | None]:
            pieces = 0
            try:
                async for _ in provider.astream([Message.user("你好")]):
                    pieces += 1
            except ModelTimeoutError as exc:
                return pieces, type(exc).__name__, str(exc)
            return pieces, None, None

        # ① 空闲卡住：第一片正常，第二片迟迟不来
        idle_pieces, idle_type, idle_error = await _collect(
            IdleTimeoutProvider(_Drip("vendor:slow", [0.01, 0.3]), idle_timeout=0.05)
        )
        # ② 总时长用尽：每片都不慢，但加起来超了上限
        total_pieces, total_type, total_error = await _collect(
            IdleTimeoutProvider(
                _Drip("vendor:chatty", [0.02] * 6), idle_timeout=0.05, total_timeout=0.05
            )
        )
        # ③ 构造期校验：total 小于 idle 的话，idle 形同虚设
        try:
            IdleTimeoutProvider(_Drip("vendor:x", []), idle_timeout=0.5, total_timeout=0.1)
            config_error = None
        except ValueError as exc:
            config_error = str(exc)

        _record(meter, request, ok=True)
        return Response.json(
            {
                "idle": {"pieces": idle_pieces, "error": idle_error, "error_type": idle_type},
                "total": {"pieces": total_pieces, "error": total_error, "error_type": total_type},
                "config_rejected": config_error,
                "note": "两种超时都是 ModelTimeoutError，但文本写清是「没有新数据」还是「总时长用尽」",
            }
        )

    async def agent_model_reasoning(request: Request) -> Response:
        """思考内容（reasoning_content）的解析、透出与回传。

        两件事必须同时成立，只做一半就是线上故障：思考内容**不能**混进对话正文
        （混进去等于把内部推理发给用户），又**必须**在下一轮原样回传（DeepSeek /
        Qwen3 这类端点在缺少它时直接 400）。
        """
        class _Thinker(BaseModelProvider):
            @property
            def model_id(self) -> str:
                return "vendor:thinker"

            async def _astream(self, messages: Any, *, tools: Any, **options: Any) -> Any:
                yield ModelChunk(delta_reasoning="用户问的是退款，")
                yield ModelChunk(delta_reasoning="先确认时间范围。")
                yield ModelChunk(delta_text="7 天内可以全额退款。", usage=Usage(9, 12))

        provider = _Thinker()
        response = await provider.ainvoke([Message.user("怎么退款")])
        meta = dict(response.message.meta or {})
        reasoning = meta.get("reasoning_content")

        # 回传：把带 meta 的回复放进下一轮请求，看适配器有没有真的写回请求体
        captured: dict[str, Any] = {}

        def capture(body: Mapping[str, Any]) -> Any:
            captured.update(dict(body))
            yield 'data: {"choices":[{"delta":{"content":"好的"}}]}\n\n'
            yield "data: [DONE]\n\n"

        compat = OpenAICompatibleProvider(api_key="sk-demo", model="demo", transport=capture)
        await compat.ainvoke(
            [Message.user("怎么退款"), response.message]
        )
        assistant = next(
            (item for item in captured.get("messages", []) if item.get("role") == "assistant"), {}
        )

        _record(meter, request, ok=True)
        return Response.json(
            {
                "text": response.message.text,
                "reasoning": reasoning,
                "text_contains_reasoning": "先确认时间范围" in response.message.text,
                "outbound_assistant_message": assistant,
                "reasoning_echoed": assistant.get("reasoning_content") == reasoning,
                "note": "思考内容单独放 meta：不进正文，但必须原样回传，否则严格实现的供应商直接 400",
            }
        )

    async def agent_model_passthrough(request: Request) -> Response:
        """供应商私有参数原样透传，同时守住几个不能改的保留键。

        私有参数（enable_thinking / thinking_budget / search_options）没法在 SDK 里
        枚举 —— 各家的名字和含义都不同，硬编码等于把 SDK 绑死在某几家的当前版本上。
        但 model / messages / stream / stream_options / tools 的形状必须由适配器保证，
        让宿主覆盖只会造出无法解析的响应。
        """
        captured: dict[str, Any] = {}

        def capture(body: Mapping[str, Any]) -> Any:
            captured.update(dict(body))
            yield 'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
            yield "data: [DONE]\n\n"

        provider = OpenAICompatibleProvider(
            api_key="sk-demo", model="demo-model", base_url="https://example.com/v1", transport=capture
        )
        await provider.ainvoke(
            [Message.user("hi")],
            temperature=0.3,
            top_p=0.9,
            enable_thinking=True,
            thinking_budget=2048,
            search_options={"k": 1},
            model="hacked",
            stream=False,
            stream_options={"x": 1},
            cache=None,
        )

        _record(meter, request, ok=True)
        return Response.json(
            {
                "payload_keys": sorted(captured),
                "passthrough": {
                    key: captured.get(key)
                    for key in ("temperature", "top_p", "enable_thinking", "thinking_budget", "search_options")
                },
                "reserved_untouched": {
                    "model": captured.get("model"),
                    "stream": captured.get("stream"),
                    "stream_options": captured.get("stream_options"),
                },
                "none_dropped": "cache" not in captured,
                "note": "保留键不被覆盖、None 不写进请求体——有些供应商把显式 null 当成「清空这个参数」",
            }
        )

    def agent_model_normalization(request: Request) -> Response:
        """工具名清洗与 base_url 规范化——两个「不写就变成线上 400/404」的缺口。

        症状都和真实原因无关：工具名里带中文或超过 64 字符会被严格实现 400；
        base_url 写成完整端点会拼出 ``.../chat/completions/chat/completions`` 变成 404，
        而且**宿主的「测试连接」还能通**（那一侧自己剥了一次端点）。
        """
        id_cases = [
            "builtin.read_file",
            "plugin:acme.crm/lookup v2",
            "订单查询工具",
            "1234567890" * 7,
        ]
        names = [
            {"id": item, "flattened": flatten_tool_name(item), "length": len(flatten_tool_name(item))}
            for item in id_cases
        ]
        urls = [
            "https://openrouter.ai/api/v1/chat/completions",
            "https://x/v1/",
            "https://x/openai/completions",
            "https://x/api/v1",
        ]
        normalized = [
            {"input": item, "output": normalize_base_url(item)} for item in urls
        ]
        provider = OpenAICompatibleProvider(
            api_key="sk-demo", model="m", base_url="https://x/api/v1/chat/completions"
        )

        _record(meter, request, ok=True)
        return Response.json(
            {
                "tool_names": names,
                "base_urls": normalized,
                "provider_base_url": provider.base_url,
                "max_name_length": TOOL_NAME_MAX,
                "note": "补前缀必须在截断之前：反过来会让 64 字符的数字开头名变成 69 字符，撞穿 {1,64} 硬校验",
            }
        )

    async def mcp_oauth(request: Request) -> Response:
        """真跑 PKCE 流程与令牌刷新；**只有 token 端点那一跳**被注入的 transport 顶替。

        面板不可能要求用户先在某家授权服务器注册一个客户端，所以这里用注入的
        transport 回一个形如授权服务器的响应。PKCE 的 code_challenge 生成、
        state 拼接、过期判定与自动刷新都是真逻辑——被替换的只有 HTTP 传输。
        """
        payload = _as_object(request.json())
        seen: list[dict[str, Any]] = []

        def fake_transport(
            url: str, headers: Mapping[str, str], body: bytes, timeout: float
        ) -> Mapping[str, Any]:
            form = body.decode("utf-8", errors="replace")
            is_refresh = "grant_type=refresh_token" in form
            seen.append({"url": url, "body": form, "refresh": is_refresh})
            if is_refresh:
                return {
                    "access_token": f"refreshed-{len(seen)}",
                    "expires_in": 3600,
                    "refresh_token": "refresh-demo",
                    "scope": "mcp",
                    "token_type": "Bearer",
                }
            return {
                "access_token": f"access-{len(seen)}",
                "expires_in": 3600,
                "refresh_token": "refresh-demo",
                "scope": "mcp",
                "token_type": "Bearer",
            }

        client = OAuthClient(
            client_id=str(payload.get("client_id") or "demo-client"),
            authorization_endpoint=str(
                payload.get("authorization_endpoint") or "https://auth.example.com/authorize"
            ),
            token_endpoint=str(
                payload.get("token_endpoint") or "https://auth.example.com/token"
            ),
            redirect_uri=str(payload.get("redirect_uri") or "http://localhost:8080/cb"),
            scopes=["mcp"],
            transport=fake_transport,
        )

        authorization_url, verifier = client.authorization_url(state="demo-state")

        # 错误路径也真跑一次：空 code 换 token 必须被拒，而不是静默拿到一个废令牌
        missing_code_error: str | None = None
        try:
            await client.exchange("", verifier)
        except OAuthError as exc:
            missing_code_error = str(exc)

        token = await client.exchange("demo-code", verifier)
        headers_before = dict(await client.aheaders())

        # 把令牌拨到过期，验证「取头时自动刷新」这条线上真会撞到的路径
        client.set_token(
            OAuthToken(
                access_token=token.access_token,
                expires_at=time.time() - 10,
                refresh_token=token.refresh_token,
            )
        )
        headers_after = dict(await client.aheaders())
        refreshed = client.token

        _record(meter, request, ok=True)
        return Response.json(
            {
                "authorization_url": authorization_url,
                "code_verifier": verifier,
                "missing_code_error": missing_code_error,
                "authorization_calls": seen,
                "access_token": token.access_token,
                "expires_at": token.expires_at,
                "headers_before_expiry": headers_before,
                "headers_after_refresh": headers_after,
                "refreshed_token": refreshed.access_token if refreshed else None,
                "note": "token 端点的 HTTP 一跳被注入 transport 顶替；PKCE/state/刷新是真逻辑",
            }
        )

    def plugins_list(request: Request) -> Response:
        """已装上的插件 + 可试装的示例包。"""
        _record(meter, request, ok=True)
        return Response.json(
            {
                "loaded": [
                    {
                        "package": item.package,
                        "module_id": item.module_id,
                        "tools": list(item.tools),
                    }
                    for item in plugins.loaded
                ],
                "samples": ["demo_plugins.hello", "demo_plugins.too_new"],
            }
        )

    def plugins_load(request: Request) -> Response:
        """真实装一个插件：返回预检阶段、原因与 remedy。"""
        payload = _as_object(request.json())
        package = str(payload.get("package") or "").strip()
        if not package:
            raise _BadRequest("package 不能为空")
        report = plugins.load(package)
        _record(meter, request, ok=report.ok)
        return Response.json(
            {
                "ok": report.ok,
                "package": report.package,
                "module_id": report.module_id,
                "tools": list(report.tools),
                "duration_ms": report.duration_ms,
                "stage": str(report.stage) if report.stage else None,
                "reason": report.reason,
                "remedy": report.remedy,
            }
        )

    def admin_panel(request: Request) -> Response:
        """一条受 admin scope 保护的路由：没 scope 就是 403，用来演示策略真的在拦。

        Action 带上本主体的租户：admin 面板也是「属于某个租户的资源」，
        不填就会先被 ``TenantMatch`` 拒——那条规则拒的是「没声明归属」，
        而不是「你没权限」，两者在运维上指向完全不同的处理。
        """
        principal = _principal_of(request)
        action = Action(
            "admin",
            "read",
            {"resource_tenant": principal.tenant_id} if principal.tenant_id else {},
        )
        decision = policy.evaluate(principal, action)
        if not decision.allowed:
            _record(meter, request, ok=False)
            raise _Forbidden(decision.reason)
        _record(meter, request, ok=True)
        return Response.json({"ok": True, "policy": decision.policy_name})

    def _borrow_once(hold_ms: int) -> dict[str, Any]:
        """真借一条会话，持有 ``hold_ms`` 后归还。单次与并发两个端点共用它。"""
        started = time.perf_counter()
        with sessions.session() as session:
            session.hits += 1
            session_borrowed[0] += 1
            if hold_ms:
                time.sleep(hold_ms / 1000.0)
            stats = sessions.stats()
            return {
                "session_id": session.id,
                "hits": session.hits,
                "reused": session.hits > 1,
                "created": session_created[0],
                "idle": stats["idle"],
                "in_use": stats["in_use"],
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            }

    def session_stats(request: Request) -> Response:
        """池的实时快照。GET 无副作用，可反复点。"""
        _record(meter, request, ok=True)
        return Response.json(
            {
                **sessions.stats(),
                "created": session_created[0],
                "borrowed": session_borrowed[0],
            }
        )

    def session_borrow(request: Request) -> Response:
        """借一条会话：第一次是新建，后面是复用——面板上能亲眼看到 ``created`` 不涨。"""
        payload = _as_object(request.json())
        hold_ms = _integer_in_range(payload.get("hold_ms"), "hold_ms", 0, 5000, default=0)
        try:
            result = _borrow_once(hold_ms)
        except SessionPoolError as exc:
            # 409 而不是 400：参数没错，是资源忙——这两类在客户端该走的恢复动作不同。
            _record(meter, request, ok=False)
            return Response.error(409, "SESSION_POOL_BUSY", str(exc))
        _record(meter, request, ok=True)
        return Response.json(result)

    async def session_burst(request: Request) -> Response:
        """并发借 n 条，用来看上限是否真的挡住了。

        每个借用在**线程**里跑：``hold_ms`` 是 ``time.sleep``，直接在事件循环里 gather
        等于串行，面板上就永远等不到超时——那会把「上限生效」演示成「上限没生效」。
        """
        payload = _as_object(request.json())
        count = _integer_in_range(payload.get("n"), "n", 1, 8, default=4)
        hold_ms = _integer_in_range(payload.get("hold_ms"), "hold_ms", 0, 5000, default=300)

        def _attempt() -> dict[str, Any]:
            try:
                return {"ok": True, **_borrow_once(hold_ms)}
            except SessionPoolError as exc:
                return {"ok": False, "error": str(exc)}

        results = await asyncio.gather(*(asyncio.to_thread(_attempt) for _ in range(count)))
        succeeded = sum(1 for item in results if item["ok"])
        _record(meter, request, ok=succeeded == count)
        return Response.json(
            {
                "n": count,
                "hold_ms": hold_ms,
                "ok": succeeded,
                "timeout": count - succeeded,
                "results": results,
                **sessions.stats(),
            }
        )

    async def run_cancel_demo(request: Request) -> Response:
        """真跑一张三节点图并在中途取消，把三件事一次说清。

        ``where=before``：开跑前就取消 → 第一个节点边界就停，图一步都不跑。
        ``where=inside``：节点二里取消 → 节点内协作点立刻停，节点二不产出。

        返回里同时给出：``status``（引擎结论）、``run_state``（store 里的状态）、
        ``audit``（run.cancel 落了几条）、``events``（时序）。少了任何一项，
        "到底停没停"就只能靠猜。
        """
        gateway.require_scope(request.principal, "chat")
        payload = _as_object(request.json())
        where = str(payload.get("where") or "inside").strip()
        if where not in {"inside", "before"}:
            raise _BadRequest("where 只能是 inside / before")

        subject = getattr(request.principal, "subject_id", "anonymous") or "anonymous"
        control = MemoryRunControlStore()
        run_id = f"demo-cancel-{secrets.token_hex(4)}"
        captured: list[Any] = []
        events: list[tuple[str, dict[str, Any]]] = []

        class _Sink:
            def write(self, event: Any) -> None:
                captured.append(event)

        def _on_event(event_type: str, data: dict[str, Any], checkpoint: Any = None) -> None:
            events.append((event_type, dict(data)))

        def node_one(cfg: Any, state: Any) -> dict[str, Any]:
            return {"step1": True}

        def node_two(cfg: Any, state: Any) -> dict[str, Any]:
            if where == "inside":
                control.request_cancel(
                    run_id, reason="演示：节点二里点的取消", requested_by=subject
                )
                check_cancelled()
            return {"step2": True}

        def node_three(cfg: Any, state: Any) -> dict[str, Any]:
            return {"step3": True}

        registry = NodeRegistry(app_id="demo.cancel")
        for name, impl in (("one", node_one), ("two", node_two), ("three", node_three)):
            registry.register(NodeDecl(type=name, versions=(1,)), impl)
        demo_graph = GraphSpec(
            id="demo-cancel",
            nodes=(
                NodeSpec(id="one", type="one"),
                NodeSpec(id="two", type="two"),
                NodeSpec(id="three", type="three"),
            ),
            edges=(
                EdgeSpec(source="one", target="two", router=None),
                EdgeSpec(source="two", target="three", router=None),
            ),
            entry="one",
        )
        engine = Engine(demo_graph, registry, RouterRegistry(), control=control, audit_sink=_Sink())
        if where == "before":
            control.request_cancel(run_id, reason="演示：开跑前就取消", requested_by=subject)

        result = engine.run(run_id=run_id, on_event=_on_event)
        _record_final = control.state(run_id)

        _record(meter, request, ok=True)
        return Response.json(
            {
                "where": where,
                "run_id": run_id,
                "status": result.status,
                "path": list(result.path),
                "state": dict(result.state),
                "cancel": result.cancel.to_dict() if result.cancel else None,
                "run_state": _record_final.value if _record_final else None,
                "audit": [
                    {
                        "action": event.action,
                        "actor": event.actor.subject_id,
                        "resource": event.resource.id,
                        "reason": event.extra.get("reason"),
                    }
                    for event in captured
                ],
                "events": [
                    {"type": kind, "status": data.get("status")}
                    for kind, data in events
                    if kind in {"run_start", "node_start", "cancel", "run_end"}
                ],
            }
        )

    async def context_assemble(request: Request) -> Response:
        """真跑一次 ``ContextAssembler.build``：把 budget 调小，看谁先被丢。

        面板上几格可以随手改：``turns`` / ``knowledge`` / ``tools`` 决定压进来多少东西，
        ``budget`` 决定丢多少。想复现线上的"那条记忆怎么没进上下文"，就把这几格调成
        当时的规模。
        """
        payload = _as_object(request.json())
        budget = _integer_in_range(payload.get("budget"), "budget", 50, 8000, default=400)
        reserve = _integer_in_range(
            payload.get("reserve_output"), "reserve_output", 0, 4000, default=0
        )
        turns = _integer_in_range(payload.get("turns"), "turns", 0, 40, default=12)
        memories = _integer_in_range(payload.get("memories"), "memories", 0, 5, default=1)
        knowledge = _integer_in_range(payload.get("knowledge"), "knowledge", 0, 5, default=2)
        tool_count = _integer_in_range(payload.get("tools"), "tools", 0, 8, default=3)

        layers = [
            Layer("system", CtxPriority.P0, messages=(Message.system("你是助手，回答简洁。"),)),
            Layer("user", CtxPriority.P0, messages=(Message.user("解释一下上下文预算。"),)),
        ]
        if tool_count:
            layers.append(
                Layer(
                    "tools",
                    CtxPriority.P1,
                    tools=tuple(
                        {
                            "name": f"tool_{index}",
                            "description": "示例工具：用来说明工具 schema 也吃预算",
                        }
                        for index in range(tool_count)
                    ),
                )
            )
        for index in range(memories):
            layers.append(
                Layer(
                    f"memory:{index}",
                    CtxPriority.P2,
                    messages=(Message.system(f"用户事实 {index}：偏好简洁回答，使用中文。"),),
                    score=0.9 - index * 0.1,
                )
            )
        for index in range(knowledge):
            layers.append(
                Layer(
                    f"knowledge:{index}",
                    CtxPriority.P2,
                    messages=(Message.system(f"文档片段 {index}：" + "内容" * 60),),
                    score=0.6 - index * 0.1,
                )
            )
        if turns:
            layers.append(
                Layer(
                    "history",
                    CtxPriority.P3,
                    messages=tuple(
                        Message.user(f"第 {index} 轮：这是一条用于占预算的历史消息。")
                        for index in range(turns)
                    ),
                )
            )

        try:
            assembled = ContextAssembler(
                ContextBudget(max_tokens=budget, reserve_output=reserve)
            ).build(layers)
        except ContextOverflowError as exc:
            # P0 超预算是配置问题，400 比 500 诚实：调用方要改的是 budget 或系统提示。
            # 直接返回而不是 raise _BadRequest：错误码要精确到 context_overflow，
            # 落到 mapper 会被统一成 bad_request，调用方就分不清是哪个参数不对了
            _record(meter, request, ok=False)
            return Response.error(400, exc.code, str(exc))

        _record(meter, request, ok=True)
        return Response.json(
            {
                "budget": budget,
                "reserve_output": reserve,
                "available": budget - reserve,
                "tokens": assembled.tokens,
                "over_budget": assembled.over_budget,
                "messages": len(assembled.messages),
                "tools": len(assembled.tools),
                "dropped": list(assembled.dropped),
                "notes": list(assembled.notes),
                "explain": assembled.explain(),
                "traces": [
                    {
                        "name": trace.name,
                        "priority": trace.priority.name,
                        "tokens": trace.tokens,
                        "kept": trace.kept,
                        "action": trace.action,
                        "note": trace.note,
                    }
                    for trace in assembled.traces
                ],
            }
        )

    async def agent_structured(request: Request) -> Response:
        """真跑一次 ``StructuredRunner.ainvoke``：换 payload 看校验结果与走了哪级。"""
        payload = _as_object(request.json())
        bad = bool(payload.get("bad"))
        fact_provider = _FactProvider("demo/structured")
        fact_provider.payload = {"ok": "不是布尔值"} if bad else {"ok": True}
        fmt = ResponseFormat(
            schema={
                "type": "object",
                "properties": {"ok": {"type": "boolean"}},
                "required": ["ok"],
            },
            repair_attempts=1,
        )
        runner = StructuredRunner(fact_provider, fmt)
        try:
            result = await runner.ainvoke([Message.user("给出结构化结论")])
            _record(meter, request, ok=True)
            return Response.json({
                "ok": True,
                "value": result.value,
                "via": result.via,
                "repairs": result.repairs,
                "calls": fact_provider.calls,
            })
        except Exception as exc:  # StructuredOutputError：带原文与错误清单
            _record(meter, request, ok=False)
            return Response.json({
                "ok": False,
                "error_code": getattr(exc, "code", type(exc).__name__),
                "errors": list(getattr(exc, "errors", []) or [str(exc)]),
                "text": getattr(exc, "text", ""),
                "calls": fact_provider.calls,
            })

    async def model_cache_demo(request: Request) -> Response:
        """真跑两次同一请求：第二次命中缓存，看 hits 与 skip_reasons。"""
        payload = _as_object(request.json())
        enabled = payload.get("enabled")
        policy = CachePolicy(
            enabled=bool(enabled) if enabled is not None else True,
            temperature_max=0.2,
        )
        cached = CachingProvider(_EchoProvider("demo/cache", pieces=2), policy=policy)
        messages = [Message.user("同一句话，问两次")]
        outputs = []
        for _ in range(2):
            response = await cached.ainvoke(messages)
            outputs.append(response.message.text)
        stats = cached.stats.as_dict()
        _record(meter, request, ok=True)
        return Response.json({
            "enabled": policy.enabled,
            "same_text": outputs[0] == outputs[1],
            "text": outputs[0],
            "hits": stats["hits"],
            "misses": stats["misses"],
            "skip_reasons": stats["skip_reasons"],
        })

    async def knowledge_parse_demo(request: Request) -> Response:
        """真跑一次文档解析：换 filename 看选了哪个解析器、块带什么 locator。"""
        from apexpilot.modules.knowledge.parsers import default_registry

        payload = _as_object(request.json())
        filename = str(payload.get("filename") or "guide.md")
        text = str(payload.get("text") or "# 标题\n\n第一段正文\n\n第二段正文")
        registry = default_registry()
        try:
            parsed = registry.parse(text.encode("utf-8"), filename=filename)
        except Exception as exc:
            _record(meter, request, ok=False)
            return Response.json({
                "ok": False,
                "error_code": getattr(exc, "code", type(exc).__name__),
                "message": str(exc),
            })
        _record(meter, request, ok=True)
        return Response.json({
            "ok": True,
            "parser": parsed.parser,
            "blocks": [
                {"text": block.text, "locator": dict(block.locator)}
                for block in parsed.blocks
            ],
            "extensions": list(registry.extensions()),
        })

    async def agent_compress(request: Request) -> Response:
        """真跑一次 ``compress_history``：改 ``turns`` 看压了几条，连点两次看缓存命中。"""
        payload = _as_object(request.json())
        turns = _integer_in_range(payload.get("turns"), "turns", 2, 40, default=8)
        threshold = _integer_in_range(payload.get("threshold"), "threshold", 2, 100, default=6)
        keep_recent = _integer_in_range(payload.get("keep_recent"), "keep_recent", 1, 50, default=2)
        if keep_recent >= threshold:
            raise _BadRequest(
                f"keep_recent({keep_recent}) 必须小于 threshold({threshold})，否则永远不会触发压缩"
            )
        summarizer.fail = bool(payload.get("fail") or False)
        summarizer.delay = float(payload.get("delay_s") or 0.0)

        history = _demo_history(turns)
        calls_before = summarizer.calls
        result = await compress_history(
            history,
            model=summarizer,
            threshold=threshold,
            keep_recent=keep_recent,
            timeout=0.5,
            # ``fail`` 时不走缓存：缓存键只看「被压掉那段的内容」，与供应商是否失败无关。
            # 不绕过的话，先点一次成功、再勾 fail 会直接命中缓存，面板上永远看不到降级——
            # 而「降级」恰恰是这个开关存在的唯一理由。
            cache=None if summarizer.fail else summary_cache,
        )
        _record(meter, request, ok=True)
        summary = next(
            (
                message.text
                for message in result.messages
                if message.text and message.text.startswith(SUMMARY_PREFIX)
            ),
            None,
        )
        return Response.json(
            {
                "turns": turns,
                "threshold": threshold,
                "keep_recent": keep_recent,
                "before": len(history),
                "after": len(result.messages),
                "summarized": result.summarized,
                "used_model": result.used_model,
                "cached": result.cached,
                "model_calls": summarizer.calls - calls_before,
                "cache_size": len(summary_cache),
                "note": result.note,
                "summary": summary,
            }
        )

    def agent_recall(request: Request) -> Response:
        """真跑一次 ``recall_relevant``：按 query 把早期历史里的**原话**捞回来。

        换个 ``query`` 再点一次会命中另一条——这才叫检索。
        """
        payload = _as_object(request.json())
        query = str(payload.get("query") or "").strip()
        if not query:
            raise _BadRequest("query 不能为空")
        turns = _integer_in_range(payload.get("turns"), "turns", 1, 6, default=6)
        top_k = _integer_in_range(payload.get("top_k"), "top_k", 1, 10, default=3)
        keep_recent = _integer_in_range(payload.get("keep_recent"), "keep_recent", 0, 20, default=2)
        max_chars = _integer_in_range(payload.get("max_chars"), "max_chars", 20, 4000, default=600)
        raw_min = payload.get("min_score")
        try:
            min_score = 0.2 if raw_min is None else float(raw_min)
        except (TypeError, ValueError) as exc:
            raise _BadRequest(f"min_score 必须是 0..1 的数字，当前 {raw_min!r}") from exc
        if not 0.0 <= min_score <= 1.0:
            raise _BadRequest(f"min_score 必须在 0..1，当前 {min_score}")

        history = _recall_history(turns)
        result = recall_relevant(
            history,
            query,
            top_k=top_k,
            min_score=min_score,
            max_chars=max_chars,
            keep_recent=keep_recent,
        )
        _record(meter, request, ok=True)
        return Response.json(
            {
                "query": query,
                "turns": turns,
                "top_k": top_k,
                "min_score": min_score,
                "keep_recent": keep_recent,
                "history_size": len(history),
                "scanned": result.scanned,
                "injected": len(result.hits),
                "note": result.note,
                "message": result.message.text if result.message else None,
                # 分数只给 3 位小数：面板上比较用的，多给几位只会让人误以为精度有意义
                "hits": [
                    {
                        "index": hit.index,
                        "role": hit.role,
                        "score": round(hit.score, 3),
                        "text": hit.text,
                    }
                    for hit in result.hits
                ],
            }
        )

    # ------------------------------------------------------------ 执行重放（模型 tape）
    #
    # 三个动作都能单独点，compare 一次跑完三步：
    #
    # - record：打一次真实 provider，把完整 chunk 序列写进 tape；
    # - play：wrapped=None，**不碰模型**，按同样请求放回逐 chunk 一致的响应；
    # - miss：换一条没录过的请求回放，必须抛 TapeMissError。
    #
    # miss 这一步是重点：replay 模式一旦允许静默降级，确定性测试就退化成
    # 「偶尔联网、偶尔结果不同」却仍然绿——比没有 tape 更糟。
    REPLAY_MODEL_ID = "demo/tape"

    def _has_tape() -> bool:
        return any(
            (entry := tape_store.get(key)) is not None and entry.model_id == REPLAY_MODEL_ID
            for key in tape_store.keys()
        )

    def _tape_like(text: str) -> dict[str, Any]:
        """回读 store：找出「回放出来的就是这条文本」的那条 tape。

        key 由 provider 内部按内容哈希算，demo 不重复实现那套算法（算错一次就永远
        miss）——这里按 model + 文本反查，拿到的是同一条记录。
        """
        for key in reversed(tape_store.keys()):
            entry = tape_store.get(key)
            if entry is None or entry.model_id != REPLAY_MODEL_ID:
                continue
            if "".join(chunk.delta_text for chunk in entry.chunks) == text:
                return {"key": key, "entry": entry}
        return {}

    async def agent_replay(request: Request) -> Response:
        """真跑一次 tape 录制 / 回放 / 未命中。

        ``replay`` 的 provider 不持有真实供应商——这正是 tape 的价值：CI 里回放
        不需要 API key，也不可能「偶尔联网」。
        """
        gateway.require_scope(request.principal, "chat")
        payload = _as_object(request.json())
        text = str(payload.get("message") or "").strip()
        if not text:
            raise _BadRequest("message 不能为空")
        action = str(payload.get("action") or "compare").strip().lower()
        if action not in {"record", "play", "miss", "compare"}:
            raise _BadRequest(f"action 只能是 record / play / miss / compare，当前 {action!r}")
        messages = [Message.user(text)]

        async def _step_record() -> dict[str, Any]:
            provider = TapeProvider(
                _EchoProvider(REPLAY_MODEL_ID), tape_store, mode=TapeMode.RECORD
            )
            response = await provider.ainvoke(messages)
            found = _tape_like(response.message.text)
            entry = found.get("entry")
            return {
                "action": "record",
                "key": found.get("key"),
                "text": response.message.text,
                "chunks": len(entry.chunks) if entry is not None else 0,
                "usage": _usage_dict(response.usage),
                "stats": provider.stats(),
                "note": "打了一次真实 provider；只有流被完整消费才写入，中途放弃只记 partial",
            }

        async def _step_play() -> dict[str, Any]:
            if not _has_tape():
                raise _BadRequest("tape 还是空的：先点一次 record（回放不允许改打真实模型）")
            provider = TapeProvider(
                None, tape_store, mode=TapeMode.REPLAY, model_id=REPLAY_MODEL_ID
            )
            response = await provider.ainvoke(messages)
            found = _tape_like(response.message.text)
            entry = found.get("entry")
            tape_text = (
                "".join(chunk.delta_text for chunk in entry.chunks) if entry is not None else ""
            )
            return {
                "action": "play",
                "key": found.get("key"),
                "text": response.message.text,
                "chunks": len(entry.chunks) if entry is not None else 0,
                # 逐 chunk 与 tape 文件里的内容比：这才是「回放」的定义
                "matches_tape": entry is not None and response.message.text == tape_text,
                "stats": provider.stats(),
                "note": "wrapped=None：这条路径上没有真实供应商可打",
            }

        async def _step_miss() -> dict[str, Any]:
            if not _has_tape():
                raise _BadRequest("tape 还是空的：先点一次 record")
            other = [Message.user(f"{text}（这一条没录过）")]
            provider = TapeProvider(
                None, tape_store, mode=TapeMode.REPLAY, model_id=REPLAY_MODEL_ID
            )
            try:
                await provider.ainvoke(other)
            except TapeMissError as exc:
                return {
                    "action": "miss",
                    "rejected": True,
                    "code": "TAPE_MISS",
                    "error": str(exc),
                    "stats": provider.stats(),
                    "note": "replay 模式没命中就报错，绝不静默改打真实模型",
                }
            raise _BadRequest("这条请求本应未命中却回放成功——tape 里存在不该存在的 key")

        steps: list[dict[str, Any]] = []
        if action in {"record", "compare"}:
            steps.append(await _step_record())
        if action in {"play", "compare"}:
            steps.append(await _step_play())
        if action in {"miss", "compare"}:
            steps.append(await _step_miss())
        _record(meter, request, ok=True)
        return Response.json(
            {
                "action": action,
                "model_id": REPLAY_MODEL_ID,
                "store": {
                    "path": str(tape_store.path),
                    "schema_version": TAPE_SCHEMA_VERSION,
                    "tapes": len(tape_store),
                    "size_bytes": tape_store.path.stat().st_size if tape_store.path.exists() else 0,
                },
                "steps": steps,
                "note": "tape 是单文件 JSON、按 key 排序——录完可以直接提交进仓库当回归基准",
            }
        )

    def agent_replay_tapes(request: Request) -> Response:
        """列出 tape 文件内容：证明「真的落盘了、按 key 排序、能人工 review」。"""
        gateway.require_scope(request.principal, "chat")
        keys = list(tape_store.keys())
        tapes: list[dict[str, Any]] = []
        for key in keys:
            entry = tape_store.get(key)
            if entry is None:
                continue
            tapes.append(
                {
                    "key": key,
                    "model_id": entry.model_id,
                    "chunks": len(entry.chunks),
                    "text": "".join(chunk.delta_text for chunk in entry.chunks),
                    "created_at": entry.created_at,
                }
            )
        _record(meter, request, ok=True)
        return Response.json(
            {
                "count": len(tapes),
                "sorted_by_key": keys == sorted(keys),
                "path": str(tape_store.path),
                "schema_version": TAPE_SCHEMA_VERSION,
                "tapes": tapes,
            }
        )

    # ------------------------------------------------------------ 执行重放 A 层（序列对比）
    #
    # 五个场景对应规格 §4 的四种分歧 + 全一致。数据用「两份 chunk 序列」而不是直接造
    # ToolStep——走一遍 tool_sequence_from_chunks，才能证明面板看到的是真实提取路径（判断点 11）。
    _Steps = list[tuple[str, dict[str, Any]]]
    _SEQUENCE_SCENARIOS: dict[str, tuple[_Steps, _Steps]] = {
        "same": (
            [("search", {"query": "保留策略"}), ("write", {"path": "/tmp/retention"})],
            [("search", {"query": "保留策略"}), ("write", {"path": "/tmp/retention"})],
        ),
        # 中段多调一个：一步探测应报 extra@1，而不是「该调 write 调了 now」
        "extra": (
            [("search", {"query": "保留策略"}), ("write", {"path": "/tmp/retention"})],
            [
                ("search", {"query": "保留策略"}),
                ("now", {}),
                ("write", {"path": "/tmp/retention"}),
            ],
        ),
        # 中段少调一个：对称地向 missing@1
        "missing": (
            [
                ("search", {"query": "保留策略"}),
                ("now", {}),
                ("write", {"path": "/tmp/retention"}),
            ],
            [("search", {"query": "保留策略"}), ("write", {"path": "/tmp/retention"})],
        ),
        # 等长换工具：等长不探测，只能报 name_changed（判断点 13）
        "rename": ([("search", {"query": "保留策略"})], [("fetch", {"query": "保留策略"})]),
        # 工具没换、参数变了：报出路径 arguments.query
        "arguments": (
            [("search", {"query": "保留策略"})],
            [("search", {"query": "保留多久"})],
        ),
    }

    def _chunks_of(steps: _Steps) -> list[ModelChunk]:
        """把「名字 + 参数」序列变成一次录制会产出的 chunk 序列。"""
        return [
            ModelChunk(delta_tool_calls=(ToolCall(id=f"call_{i}", name=name, arguments=args),))
            for i, (name, args) in enumerate(steps)
        ]

    def agent_replay_sequence(request: Request) -> Response:
        """比一次工具调用序列：基准与实际都从 chunk 序列里提取。

        四种分歧各配一个场景，切一个就能看到 diff 长什么样。
        """
        gateway.require_scope(request.principal, "chat")
        payload = _as_object(request.json())
        scenario = str(payload.get("scenario") or "extra").strip()
        if scenario not in _SEQUENCE_SCENARIOS:
            raise _BadRequest(
                f"scenario 只能是 {' / '.join(_SEQUENCE_SCENARIOS)}，当前 {scenario!r}"
            )
        base_raw, actual_raw = _SEQUENCE_SCENARIOS[scenario]
        baseline = tool_sequence_from_chunks(_chunks_of(base_raw))
        actual = tool_sequence_from_chunks(_chunks_of(actual_raw))
        report = compare_sequences(baseline, actual)
        _record(meter, request, ok=True)
        return Response.json(
            {
                "scenario": scenario,
                "match": report.match,
                "base_len": report.base_len,
                "actual_len": report.actual_len,
                "first_divergence": None
                if report.first_divergence is None
                else report.first_divergence.to_dict(),
                "base": [item.to_dict() for item in baseline],
                "actual": [item.to_dict() for item in actual],
                "note": "只比调用不比结果；顺序变了就是分歧；中段插入/删除由一步探测判定",
            }
        )

    # ------------------------------------------------------------ A2A（智能体间协议）
    #
    # 只做服务端侧：card（纯声明）+ JSON-RPC 三个方法 + 一个场景化演示端点。
    # 不做客户端、不做 message/stream、不做 push notification（见 P3-A2A规格.md §2）。
    def _a2a_message(
        text: str,
        *,
        task_id: str | None = None,
        interactive: bool = False,
    ) -> dict[str, Any]:
        return A2AMessage(
            role=A2ARole.USER,
            parts=(A2ATextPart(text=text),),
            message_id=f"m-{uuid.uuid4().hex[:8]}",
            task_id=task_id,
            metadata={"interactive": True} if interactive else {},
        ).to_dict()

    async def agent_resume(request: Request) -> Response:
        """审批中断全流程：落检查点 → 等批 → 按审批 ID 恢复 → 同一条审批不许二次执行。

        为什么值得一个端点：这是整条工具链里唯一「不批准就不该发生」的一环，
        而它最容易在演示里被跳过——大家通常只验证「工具能调」，不验证
        「没批的时候真的没执行」「批了之后真的只执行一次」。
        """
        gateway.require_scope(request.principal, "chat")
        payload = _as_object(request.json())
        approver = str(payload.get("approver") or "alice").strip() or "alice"
        target = str(payload.get("target") or "prod.yaml").strip() or "prod.yaml"

        checkpoints, interrupts = MemoryCheckpointStore(), MemoryInterruptStore()
        thread_id = f"approval-{uuid.uuid4().hex[:8]}"
        # 副作用计数：它是「只执行了一次」的证据，不是装饰
        commits: list[str] = []
        timeline: list[dict[str, Any]] = []

        def _draft(config: Mapping[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
            note = f"准备变更 {state['target']}（这一步无副作用）"
            timeline.append({"step": "draft", "note": note})
            return {**state, "draft": f"写入 {state['target']}"}

        def _gate(config: Mapping[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
            # 恢复时节点**从头重跑**（引擎的范式约束），所以必须靠注入的
            # __approval__ 判断「已经批过了」，否则会再次中断、永远走不到下一步。
            approval = state.get("__approval__") or {}
            if approval.get("status") == InterruptStatus.APPROVED.value:
                return {**state, "approved": True}
            timeline.append({"step": "gate", "note": "遇到中断点：落检查点，等人批"})
            raise NodeInterrupt(
                f"要向 {state['target']} 写入，需要人工批准",
                {"target": state["target"]},
            )

        def _commit(config: Mapping[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
            # 真实系统里这里就是写配置/转账/发消息。计数只为证明它跑了几次。
            commits.append("commit")
            approval = state.get("__approval__") or {}
            timeline.append({"step": "commit", "note": f"执行写入（批准人 {approval.get('by')}）"})
            return {**state, "committed": True, "committed_by": approval.get("by")}

        nodes = NodeRegistry(app_id=thread_id)
        for node_type, fn in (
            ("recipe.draft", _draft),
            ("recipe.gate", _gate),
            ("recipe.commit", _commit),
        ):
            nodes.register(NodeDecl(type=node_type, versions=(1,)), fn)
        graph = GraphSpec(
            id=f"{thread_id}-graph",
            entry="draft",
            nodes=(
                NodeSpec(id="draft", type="recipe.draft"),
                NodeSpec(id="gate", type="recipe.gate"),
                NodeSpec(id="commit", type="recipe.commit"),
            ),
            edges=(
                EdgeSpec(source="draft", target="gate"),
                EdgeSpec(source="gate", target="commit"),
            ),
        )
        engine = Engine(
            graph,
            nodes,
            RouterRegistry(),
            checkpoints=checkpoints,
            interrupts=interrupts,
            thread_id=thread_id,
        )

        first = engine.run({"target": target})
        approval_id = first.approval_id or ""
        waiting = interrupts.pending(thread_id)
        interrupts.resolve(
            approval_id, InterruptStatus.APPROVED, by=approver, reason="demo 面板批准"
        )
        resumed = engine.resume(approval_id)

        # 同一条审批再恢复一次：应当被拒绝。这不是防御性代码，是演示的一部分——
        # 没有这一条，谁都不知道「批准只算一次」到底是不是真的。
        again: dict[str, Any]
        try:
            engine.resume(approval_id)
            again = {"rejected": False, "type": "", "error": ""}
        except AlreadyResumedError as exc:
            again = {"rejected": True, "type": type(exc).__name__, "error": str(exc)}

        _record(meter, request, ok=True)
        return Response.json(
            {
                "thread_id": thread_id,
                "target": target,
                "approval_id": approval_id,
                "interrupted": {
                    "status": first.status,
                    "node": first.interrupt.node_id if first.interrupt else None,
                    "request": first.interrupt.request if first.interrupt else "",
                },
                "waiting": [
                    {
                        "approval_id": record.approval_id,
                        "status": record.status.value,
                        "request": record.request,
                        "node_id": record.node_id,
                    }
                    for record in waiting
                ],
                "approved_by": approver,
                "resumed": {
                    "status": resumed.status,
                    "committed": bool(resumed.state.get("committed")),
                    "committed_by": resumed.state.get("committed_by"),
                },
                "resume_again": again,
                # 证据：副作用只发生了一次。两次恢复都成功的话这里会是 2
                "side_effects": {"commit_executions": len(commits)},
                "timeline": timeline,
            }
        )

    async def app_orchestrate(request: Request) -> Response:
        """四种编排里的 D（角色协作）：每轮重建上下文，发言人始终以正确角色回应。"""
        gateway.require_scope(request.principal, "chat")
        payload = _as_object(request.json())
        topic = str(payload.get("topic") or "把 SDK 的可观测性补齐").strip()
        if not topic:
            raise _BadRequest("topic 不能为空：没有主题，两个角色只会互相打招呼")
        max_turns = _integer_in_range(payload.get("max_turns"), "max_turns", 2, 8, default=4)

        roles = (
            ("产品", "你从用户价值出发，用一句话提出一个必须满足的要求。"),
            ("架构", "你从实现成本出发，用一句话指出这个要求最大的风险。"),
        )
        agents = [
            AppAgent(
                name=name,
                agent=Agent(
                    name=name,
                    instructions=instructions,
                    # 回显供应商：编排、状态流转、轮次收敛都是真的，只有「思考」是假的
                    model=_EchoProvider(f"demo/{name}"),
                    tools=(),
                    limits=AgentLimits(max_steps=1),
                ),
            )
            for name, instructions in roles
        ]
        graph = GraphSpec(
            id=f"recipe-team-{uuid.uuid4().hex[:8]}",
            entry="discuss",
            nodes=(
                NodeSpec(
                    id="discuss",
                    type=GROUP_NODE_TYPE,
                    config={
                        "participants": tuple(name for name, _ in roles),
                        "input_key": "input",
                        "output_key": "output",
                        "transcript_key": "transcript",
                        "max_turns": max_turns,
                        # 关掉收敛词：回显供应商会把 prompt 原样吐回来，而 prompt 里
                        # 恰好写着「请包含 [DONE]」——不关的话第一句就收敛，只跑 1 条
                        "stop_token": "",
                    },
                ),
            ),
            edges=(),
        )
        team = App(name="recipe-team", graph=graph, agents=agents)
        result = await team.arun({"input": topic})

        _record(meter, request, ok=True)
        return Response.json(
            {
                "mode": "group",
                "topic": topic,
                "max_turns": max_turns,
                "participants": [name for name, _ in roles],
                "transcript": list(result.state.get("transcript") or ()),
                "output": result.state.get("output"),
                "steps": result.steps,
                "path": list(result.path),
                "note": (
                    "每轮把已有发言拼成一段 user 输入再发给下一位，不共享 messages 列表——"
                    "共享会让 B 看到「自己说过的话」，角色彻底错乱"
                ),
            }
        )

    def a2a_card(request: Request) -> Response:
        """能力声明。生产里应挂在 ``/.well-known/agent-card.json``。"""
        gateway.require_scope(request.principal, "chat")
        _record(meter, request, ok=True)
        return Response.json(a2a.card.to_dict())

    async def a2a_rpc(request: Request) -> Response:
        """标准 JSON-RPC 入口：body 原样交给协议核心，不做二次解析。"""
        gateway.require_scope(request.principal, "chat")
        # request.body 是原始字节：A2A 的 client 会按 JSON-RPC 发，多解析一次只会多一层出错点
        text = await a2a.handle_rpc(request.body)
        if not text:
            return Response.json({"note": "notification 按规范不回包"})
        _record(meter, request, ok=True)
        return Response.json(json.loads(text))

    def a2a_tasks_list(request: Request) -> Response:
        """列出本进程里见过的任务（面板观测用；生产里这是平台侧的事）。"""
        gateway.require_scope(request.principal, "chat")
        context_id = str(request.query.get("context") or "")
        tasks = a2a.store.list_by_context(context_id) if context_id else a2a.store.list_all()
        _record(meter, request, ok=True)
        return Response.json(
            {
                "context": context_id or None,
                "count": len(tasks),
                "tasks": [task.to_dict() for task in tasks],
                "note": "内存 store 重启即空；生产必须换持久实现",
            }
        )

    async def a2a_demo(request: Request) -> Response:
        """一次跑完整条链路，返回每一步的任务快照。

        四个场景覆盖 A2A 的四条主要路径：短任务直接完成、需要补充输入、取消进行中的
        任务、以及取消已终态的任务（必须被拒绝）。
        """
        gateway.require_scope(request.principal, "chat")
        payload = _as_object(request.json())
        scenario = str(payload.get("scenario") or "complete").strip()
        text = str(payload.get("text") or "把发布顺序讲一遍").strip()
        if not text:
            raise _BadRequest("text 不能为空")
        allowed = {"complete", "interactive", "cancel", "cancel-terminal"}
        if scenario not in allowed:
            raise _BadRequest(f"scenario 只能是 {' / '.join(sorted(allowed))}，当前 {scenario!r}")

        steps: list[dict[str, Any]] = []

        def _step(
            call: str,
            task: dict[str, Any] | None = None,
            *,
            error: str = "",
            code: int | None = None,
        ) -> None:
            item: dict[str, Any] = {"call": call}
            if task is not None:
                item["state"] = task["status"]["state"]
                item["task"] = task
            if error:
                item["error"] = error
            if code is not None:
                item["code"] = code
            steps.append(item)

        if scenario == "complete":
            task = await a2a.handle("message/send", {"message": _a2a_message(text)})
            _step("message/send", task)
        elif scenario == "interactive":
            first = await a2a.handle(
                "message/send", {"message": _a2a_message(text, interactive=True)}
            )
            _step("message/send", first)
            second = await a2a.handle(
                "message/send",
                {"message": _a2a_message("要逐步的", task_id=first["id"])},
            )
            _step("message/send（补输入）", second)
        elif scenario == "cancel":
            # complete 场景下任务立刻终态，取消不到；这里显式造一个进行中的任务
            running = A2ATask(
                id=f"cancel-{uuid.uuid4().hex[:8]}",
                context_id=f"ctx-{uuid.uuid4().hex[:8]}",
                status=A2ATaskStatus(A2ATaskState.WORKING),
            )
            a2a.store.put(running)
            _step("tasks/cancel", (await a2a.handle("tasks/cancel", {"id": running.id})))
        else:  # cancel-terminal
            done = await a2a.handle("message/send", {"message": _a2a_message(text)})
            _step("message/send", done)
            try:
                await a2a.handle("tasks/cancel", {"id": done["id"]})
            except JsonRpcError as exc:
                _step("tasks/cancel", error=exc.message, code=exc.code)
            else:  # pragma: no cover - 拦住了才说明判断点 8 生效
                _step("tasks/cancel", error="本应被拒绝却成功了")

        _record(meter, request, ok=True)
        return Response.json(
            {
                "scenario": scenario,
                "steps": steps,
                "note": "A2A 只做服务端：message/stream 与 push notification 不在本批",
            }
        )

    # ------------------------------------------------------ 运行时模型配置（Q-28）
    #
    # 为什么需要这一段：/model/*/probe 只做装配自检（不发真实请求），而 /agent/run
    # 一直跑脚本 provider。结果是「用户在面板填了自己的模型，方案里却还在回显」——
    # 配置和执行是断的。这里把那段接上。
    #
    # 刻意不做的：
    #   - 不落盘：写进文件等于在磁盘上留一份明文 key，而这只是个 demo。
    #   - 不回显：GET 只给后四位，避免截图、日志、复制粘贴造成二次泄露。
    #   - 不做多租户：配置是进程级的，一个 demo 进程服务一个人。
    #   - 不做「失败兜底成脚本」：配了真模型却静默回退，会让人以为配好了。
    #   - 一旦把 demo_server 暴露到公网，任何人都能改这个配置并烧你的额度。

    def _key_hint(key: str) -> str:
        """只留后四位；短 key 全遮，避免「后四位就是全文」的假脱敏。"""
        return f"***{key[-4:]}" if len(key) > 8 else "***"

    def _provider_from(config: Mapping[str, Any]) -> BaseModelProvider:
        """按配置造**真** provider。不传 transport 就是真发 HTTP —— 这正是目的。"""
        if config["kind"] == "anthropic":
            return AnthropicProvider(
                api_key=config["api_key"],
                model=config["model"],
                base_url=config["base_url"],
                vendor=config["vendor"],
                max_tokens=config["max_tokens"],
                timeout=config["timeout"],
            )
        return OpenAICompatibleProvider(
            api_key=config["api_key"],
            model=config["model"],
            base_url=config["base_url"],
            vendor=config["vendor"],
            timeout=config["timeout"],
        )

    def _model_config_payload() -> dict[str, Any]:
        if not runtime_model:
            return {
                "configured": False,
                "provider": "scripted",
                "note": "未配置：/agent/run 走 demo 脚本 provider（回显 + 固定 usage）",
            }
        return {
            "configured": True,
            "provider": f"real:{runtime_model['vendor']}:{runtime_model['model']}",
            "kind": runtime_model["kind"],
            "vendor": runtime_model["vendor"],
            "model": runtime_model["model"],
            "base_url": runtime_model["base_url"],
            "max_tokens": runtime_model["max_tokens"],
            "timeout": runtime_model["timeout"],
            "key_hint": _key_hint(runtime_model["api_key"]),
            "note": "配置只在进程内存：重启 demo_server 即回到脚本 provider",
        }

    def model_config_get(request: Request) -> Response:
        gateway.require_scope(request.principal, "chat")
        return Response.json(_model_config_payload())

    def model_config_set(request: Request) -> Response:
        gateway.require_scope(request.principal, "chat")
        payload = _as_object(request.json())
        kind = str(payload.get("kind") or "openai-compat").strip()
        if kind not in ("openai-compat", "anthropic"):
            raise _BadRequest(f"kind 只支持 openai-compat / anthropic，收到 {kind!r}")
        api_key = str(payload.get("api_key") or "").strip()
        if not api_key:
            raise _BadRequest("api_key 不能为空：不填没法真调；要清除配置请用 DELETE")
        model = str(payload.get("model") or "").strip()
        if not model:
            raise _BadRequest("model 不能为空：它就是发给端点的 model 字段")
        base_url = str(payload.get("base_url") or "").strip()
        if not base_url.startswith(("http://", "https://")):
            raise _BadRequest("base_url 必须带 http:// 或 https:// 前缀")
        vendor = str(
            payload.get("vendor") or ("anthropic" if kind == "anthropic" else "openai-compat")
        ).strip()
        # 超时上限是刻意的：180s 默认值会让面板一直转圈，用户以为卡死了
        raw_timeout = payload.get("timeout")
        timeout = 30.0 if raw_timeout in (None, "") else float(raw_timeout)
        if not 0.5 <= timeout <= 300:
            raise _BadRequest("timeout 必须在 0.5–300 秒之间")
        raw_max = payload.get("max_tokens")
        max_tokens = 4096 if raw_max in (None, "") else int(raw_max)
        if max_tokens < 1:
            raise _BadRequest("max_tokens 必须是正整数")

        config = {
            "kind": kind,
            "vendor": vendor,
            "model": model,
            "base_url": base_url,
            "api_key": api_key,
            "timeout": timeout,
            "max_tokens": max_tokens,
        }
        # 先装配一次再存：参数不合法当场报，而不是等用户点「跑方案」才炸
        provider = _provider_from(config)
        runtime_model.clear()
        runtime_model.update(config)
        _record(meter, request, ok=True)
        capabilities = provider.capabilities
        return Response.json(
            {
                "configured": True,
                "provider": f"real:{vendor}:{model}",
                "model_id": provider.model_id,
                "capabilities": {
                    "supports_tools": capabilities.supports_tools,
                    "supports_streaming": capabilities.supports_streaming,
                    "supports_vision": capabilities.supports_vision,
                },
                "key_hint": _key_hint(api_key),
                "note": "已生效：/agent/run 现在走真 provider；重启 demo_server 即失效",
            }
        )

    def model_config_clear(request: Request) -> Response:
        gateway.require_scope(request.principal, "chat")
        had = bool(runtime_model)
        runtime_model.clear()
        _record(meter, request, ok=True)
        return Response.json(
            {
                "cleared": had,
                "provider": "scripted",
                "note": "已回到脚本 provider" if had else "本来就没配置",
            }
        )

    # ------------------------------------------------------------ 单 Agent 运行
    #
    # 与 /model/invoke 的区别：这里走完整执行链——模型发起工具调用、Agent 解析并执行、
    # 结果回灌、模型给出最终答复。面板要看的「几轮、调了哪个工具、每轮多少 token」
    # 只有真跑一遍才存在，直接回显给不出来。
    async def agent_run(request: Request) -> Response:
        gateway.require_scope(request.principal, "chat")
        payload = _as_object(request.json())
        text = str(payload.get("text") or "").strip()
        if not text:
            raise _BadRequest("text 不能为空：给 agent 一句话它才有活可干")
        agent = agent_demo
        limit = payload.get("max_steps")
        if limit is not None:
            if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
                raise _BadRequest(f"max_steps 必须是正整数，收到 {limit!r}")
            # 只改本次预算，不动共享实例：面板点一次不该影响下一次
            agent = replace(agent_demo, limits=AgentLimits(max_steps=limit))

        # 配了真模型就走真模型，没配才用脚本。provider 字段必须如实报——否则
        # 「配了没生效」会一直藏着，而那正是这个端点以前的问题。
        if runtime_model:
            provider_label = f"real:{runtime_model['vendor']}:{runtime_model['model']}"
            # 真模型的指令要中性：原来那句「先用 demo.clock 查时间」是为脚本 provider
            # 写死的编排，套到真模型上会变成「不管问什么都要先调工具」。
            agent = replace(
                agent,
                model=_provider_from(runtime_model),
                instructions="你是 demo 智能体：用一句话回答用户。需要当前时间就调用 demo.clock。",
            )
            note = "模型是你配置的真 provider：链路真跑，回复内容来自你的模型"
        else:
            provider_label = "scripted"
            note = "模型是 demo 的假供应商：先发起一次工具调用，再据结果作答"

        try:
            result = await agent.run([Message.user(text)])
        except Exception as exc:
            if not runtime_model:
                raise
            # 真模型的失败原样告诉调用方（401 / 超时 / 模型不存在），不兜底成脚本：
            # 静默回退会让人以为配好了，其实一次都没通。
            _record(meter, request, ok=False)
            return Response.json(
                {
                    "provider": provider_label,
                    "error": {
                        "code": "MODEL_UPSTREAM",
                        "message": f"真模型调用失败：{type(exc).__name__}: {exc}",
                    },
                    "note": "这是上游（你的端点）的错误，不是 demo 链路的问题；改配置后重试",
                },
                status=502,
            )
        _record(meter, request, ok=True)
        return Response.json(
            {
                "text": result.message.text,
                "steps": result.steps,
                "usage": {
                    "input": result.usage.input_tokens,
                    "output": result.usage.output_tokens,
                    "total": result.usage.total_tokens,
                },
                "tools": [
                    {
                        "call_id": item.tool_call_id,
                        "ok": item.ok,
                        "value": item.value,
                        "error": item.error,
                    }
                    for item in result.tool_results
                ],
                "events": [
                    {
                        "type": event.type.value,
                        "step": event.step,
                        "text": event.text,
                        # tool_call / tool_result 才有：调了哪个工具、参数是什么。
                        # 只给 type+step 的话，面板上只能看到「第 1 轮 tool_call」，
                        # 看不到「调的是 demo.clock」——那正是这个字段存在的理由。
                        "tool_name": event.tool_call.name if event.tool_call else None,
                        "tool_arguments": (
                            dict(event.tool_call.arguments) if event.tool_call else None
                        ),
                    }
                    for event in result.events
                ],
                "provider": provider_label,
                "note": note,
            }
        )

    # ------------------------------------------------------------ 会话与消息（chat）
    #
    # 只追加：没有「编辑/删除某条消息」的接口（P3-Chat规格.md 判断点 1）。
    # 分页用 seq 游标而不是 offset：并发写入时 offset 会重（重复上一页末尾）或漏。
    def _chat_scope(request: Request) -> ChatScope:
        """归属 = 租户 + 主体。

        dev-token 不带 tenant 时归到 ``demo``：**不能**用空串——空串会让所有
        「没填租户」的用户共享同一个账本。
        """
        principal = request.principal
        return ChatScope(
            tenant_id=principal.tenant_id or "demo",
            owner_id=principal.subject_id,
        )

    def chat_conversations(request: Request) -> Response:
        gateway.require_scope(request.principal, "chat")
        rows = chat.list(_chat_scope(request))
        _record(meter, request, ok=True)
        return Response.json(
            {
                "count": len(rows),
                "conversations": [conversation.to_dict() for conversation in rows],
                "note": "只列你自己的会话（租户与主体都得匹配；别人问你「不存在」）",
            }
        )

    def chat_create(request: Request) -> Response:
        gateway.require_scope(request.principal, "chat")
        payload = _as_object(request.json())
        conversation = chat.create(_chat_scope(request), title=str(payload.get("title") or ""))
        _record(meter, request, ok=True)
        return Response.json(conversation.to_dict())

    def chat_messages(request: Request) -> Response:
        """按 ``after_seq`` 游标翻页。``seq`` 连续，所以 has_more 不必多取一条。"""
        gateway.require_scope(request.principal, "chat")
        after_raw = request.query.get("after_seq")
        limit_raw = request.query.get("limit")
        try:
            after_seq = int(after_raw) if after_raw else 0
            limit = int(limit_raw) if limit_raw else CHAT_DEFAULT_PAGE_SIZE
        except ValueError as exc:
            raise _BadRequest(f"after_seq / limit 必须是整数：{exc}") from exc
        page = chat.page(
            _chat_scope(request),
            request.params["conversation_id"],
            after_seq=after_seq,
            limit=limit,
        )
        _record(meter, request, ok=True)
        return Response.json(page.to_dict())

    async def chat_turn(request: Request) -> Response:
        """一轮对话：追加用户消息 → 跑 agent → 落库答复，全过程以事件轨迹返回。"""
        gateway.require_scope(request.principal, "chat")
        payload = _as_object(request.json())
        text = str(payload.get("text") or "").strip()
        if not text:
            raise _BadRequest("text 不能为空：空消息落库后只会让下一轮模型困惑")
        scope = _chat_scope(request)
        conversation_id = request.params["conversation_id"]
        events: list[dict[str, Any]] = []
        async for event in chat.stream_chat(scope, conversation_id, text, agent=agent_demo):
            events.append(event.to_dict())
        _record(meter, request, ok=True)
        return Response.json(
            {
                "conversation_id": conversation_id,
                "events": events,
                "page": chat.page(scope, conversation_id).to_dict(),
                "note": "只追加：没有编辑/删除单条消息；分页用 seq 游标（offset 会重/漏）",
            }
        )

    def connector_inbound(request: Request) -> Response:
        """收一条入站消息。同一个 ``external_id`` 再投一次会得到 ``duplicate=true``。"""
        payload = _as_object(request.json())
        message = InboundMessage(
            channel=str(payload.get("channel") or "echo"),
            external_id=str(payload.get("external_id") or ""),
            sender=str(payload.get("sender") or "alice"),
            text=str(payload.get("text") or ""),
            thread_id=(str(payload["thread_id"]) if payload.get("thread_id") else None),
            raw={"source": "demo"},
        )
        result = connector.receive(message)
        _record(meter, request, ok=True)
        return Response.json(
            {
                "accepted": result.accepted,
                "duplicate": result.duplicate,
                "key": result.key,
                "first_seen_at": result.first_seen_at,
                "stats": connector.stats(),
            }
        )

    async def connector_send(request: Request) -> Response:
        """按通道投递。``fail=true`` 把内置通道切到必失败，用来演示熔断。"""
        payload = _as_object(request.json())
        channel_name = str(payload.get("channel") or "echo")
        fail = payload.get("fail")
        channel = connector.channel(channel_name)
        if fail is not None and isinstance(channel, EchoChannel):
            channel.fail = bool(fail)
        result = await connector.deliver(
            channel_name,
            OutboundMessage(
                text=str(payload.get("text") or ""),
                reply_to=(str(payload["reply_to"]) if payload.get("reply_to") else None),
            ),
        )
        _record(meter, request, ok=result.ok)
        return Response.json(
            {
                "ok": result.ok,
                "channel": result.channel,
                "external_id": result.external_id,
                "attempts": result.attempts,
                "error_code": result.error_code,
                "error": result.error,
                "circuit": result.circuit,
                "stats": connector.stats(channel_name),
            }
        )

    def connector_reset(request: Request) -> Response:
        """复位熔断，不一定要等满 ``open_seconds``。"""
        payload = _as_object(request.json())
        target = payload.get("channel")
        connector.reset_circuit(str(target) if target else None)
        _record(meter, request, ok=True)
        return Response.json({"ok": True, "stats": connector.stats()})

    def connector_stats(request: Request) -> Response:
        """连接器全量视图：每通道的 sent / failed / rejected / circuit + 入站计数。"""
        _record(meter, request, ok=True)
        return Response.json(connector.stats())

    def knowledge_stats(request: Request) -> Response:
        stats = knowledge.stats()
        _record(meter, request, ok=True)
        return Response.json(
            {
                "documents": stats.documents,
                "chunks": stats.chunks,
                "vectors": stats.vectors,
                "consistent": stats.consistent,
                "dimension": stats.dimension,
                "embedding_model": stats.embedding_model,
                "chunker": stats.chunker,
                "reranker": stats.reranker,
                "docs": [
                    {"doc_id": doc.doc_id, "title": doc.title, "chunks": doc.chunks}
                    for doc in stats.docs
                ],
            }
        )

    # 观测与审计：两个面板都要能证明「默认关」与「打开后有数据」是两种状态
    async def metrics_state(request: Request) -> Response:
        """当前聚合结果。未设钩子时 ``enabled=false`` 且 ``samples`` 恒为空。"""
        return Response.json(
            {
                "enabled": metrics.enabled,
                "dropped": metrics.dropped,
                "standard": [{"name": name, "kind": kind} for name, kind in METRIC_NAMES.items()],
                "samples": [sample.as_dict() for sample in metrics.snapshot()],
            }
        )

    async def metrics_hook(request: Request) -> Response:
        """开关钩子。关掉之后热路径连字典都不建——这就是零开销的兑现方式。"""
        payload = _as_object(request.json())
        enabled = bool(payload.get("enabled", True))
        metrics.set_hook((lambda sample: None) if enabled else None)
        _record(meter, request, ok=True)
        return Response.json({"enabled": metrics.enabled, "dropped": metrics.dropped})

    async def metrics_record(request: Request) -> Response:
        """造一条计数 + 一次计时。未开钩子时调用成功但不会出现在 samples 里。"""
        payload = _as_object(request.json())
        name = str(payload.get("name") or "llm_tokens")
        value = float(payload.get("value") or 1)
        metrics.counter(name, value, route="demo")
        with metrics.timer("api_latency", route="/metrics/record", status="200"):
            pass
        _record(meter, request, ok=True)
        return Response.json(
            {
                "enabled": metrics.enabled,
                "dropped": metrics.dropped,
                "samples": [sample.as_dict() for sample in metrics.snapshot()],
            }
        )

    async def audit_state(request: Request) -> Response:
        """十个必发触发点 + 最近事件。``dropped`` 是 sink 失败的累计。"""
        return Response.json(
            {
                "required": [
                    {"action": key, "what": what} for key, what in REQUIRED_ACTIONS.items()
                ],
                "dropped": audit.dropped,
                "recent": [event.as_dict() for event in audit.recent()],
            }
        )

    async def audit_emit(request: Request) -> Response:
        """发一条审计事件。传入非法 action 会被契约拦住（只允许内置清单或 audit.custom.*）。"""
        payload = _as_object(request.json())
        action = str(payload.get("action") or "authz.denied")
        principal = request.principal
        event = audit.emit(
            action,
            actor=Actor(
                getattr(principal, "subject_id", "demo"),
                getattr(principal, "tenant_id", None),
            ),
            resource=ResourceRef(
                str(payload.get("resource_type") or "tool"),
                str(payload.get("resource_id") or "builtin.echo"),
            ),
            outcome=str(payload.get("outcome") or "deny"),
            reason_code=str(payload.get("reason_code") or ""),
            extra={
                "note": "panel",
                # 下面两个键会被 scrub_extra 丢掉——面板靠它演示"敏感键直接丢弃"
                "access_token": "sk-demo-should-not-appear",
                "credential_id": "cred-demo-1",
            },
        )
        _record(meter, request, ok=True)
        return Response.json({"event": event.as_dict(), "dropped": audit.dropped})

    # 公开演示模式（APEX_DEMO_READONLY=1）：有副作用的端点一律返回 403 说明。
    #
    # 这些端点本地开发要能点（面板就靠它们演示），所以用环境变量控制：
    # 不设该变量时行为与以前完全一致，本地与 CI 零影响。
    #
    # 为什么必须在线上关掉：``/plugins/load`` 能加载任意 Python 包（等于远程代码执行），
    # ``/sandbox/probe`` 与 ``/mcp/client/probe`` 会拉子进程，``/model/config`` 会改全局
    # 模型配置。演示站是公网可访问的，这几个入口不能开。
    readonly_demo = (os.environ.get("APEX_DEMO_READONLY") or "").strip().lower() in {
        "1",
        "true",
        "yes",
    }

    def _readonly(name: str) -> Any:
        """把一个有副作用的 handler 换成说明性的 403。

        返回 JSON 而不是让 nginx 拦：面板要能把「为什么不行」展示给人看，
        而不是一句看不出原因的 403 页面。
        """

        def denied(request: Request) -> Response:
            return Response.json(
                {
                    "error": {
                        "code": "readonly_demo",
                        "message": (
                            f"在线演示禁用了「{name}」：它会起子进程、加载代码或改动全局状态。"
                            "要看完整效果，请本地运行 `cd sdk && python -m demo_server`"
                        ),
                    }
                },
                status=403,
            )

        return denied

    router.get("/healthz", healthz)
    # 中间件：这两个端点专门用来演示统一响应与幂等（真实走过整条链）
    router.get("/mw/unified", mw_unified)
    router.post("/mw/idempotent", mw_idempotent)
    router.get("/mw/chain", mw_chain)
    router.post("/auth/dev-token", dev_token)
    router.get("/auth/whoami", whoami)
    router.post("/echo", echo)
    router.get("/usage", usage)
    router.post("/model/invoke", model_invoke)
    router.post("/model/governed", model_governed)
    router.post("/model/openai-compat/probe", model_openai_compat_probe)
    router.post("/model/anthropic/probe", model_anthropic_probe)
    router.post(
        "/mcp/client/probe",
        _readonly("MCP 客户端探针（起子进程）") if readonly_demo else mcp_client_probe,
    )
    router.post("/model/stream", model_stream)
    router.post("/model/stream/sse", model_stream_sse)
    router.get("/model/quota", model_quota)
    router.get("/rbac/state", rbac_state)
    router.post("/rbac/check", rbac_check)
    router.post("/rbac/assign", rbac_assign)
    router.get("/model/resilience/state", model_resilience_state)
    router.post("/model/resilience/flaky", model_resilience_flaky)
    router.post("/model/resilience/try", model_resilience_try)
    router.post("/knowledge/ingest", knowledge_ingest)
    router.post("/knowledge/search", knowledge_search)
    router.get("/knowledge/stats", knowledge_stats)
    router.post("/memory/put", memory_put)
    router.get("/memory/items", memory_items)
    router.post("/memory/recall", memory_recall)
    # Router 只给 get/post 便捷方法，其余方法走 add——为 DELETE 加个便捷方法
    # 只服务一个调用点，不值得往公开 API 里塞
    router.add(
        "DELETE",
        "/memory/{kind}/{key}",
        _readonly("记忆删除（多人共用同一份演示数据）") if readonly_demo else memory_forget,
    )
    router.get("/memory/extract/state", memory_extract_state)
    router.post("/memory/extract", memory_extract)
    router.post("/policy/check", policy_check)
    router.post("/kernel/instance-isolation", kernel_instance_isolation)
    router.post("/kernel/app-factory", kernel_app_factory)
    router.post("/agent/tool-schema", agent_tool_schema)
    router.get("/policy/tenant", policy_tenant)
    # 沙箱：能力矩阵（GET，无副作用）+ 实测跨进程（POST）
    router.get("/sandbox", sandboxes_capabilities)
    router.post("/sandbox/probe", _readonly("沙箱跳进程实测") if readonly_demo else sandbox_probe)
    # 补齐的 6 项：都是库内 API，没有 gateway 路由；这里是试验台的面板入口
    router.post("/sandbox/egress", sandbox_egress)
    router.post("/knowledge/embedding", knowledge_embedding)
    router.post("/knowledge/hybrid", knowledge_hybrid)
    router.post("/memory/ttl", memory_ttl)
    router.post("/agent/trace-sink", agent_trace_sink)
    # 引擎执行期发业务事件：节点里 emit，宿主 sink 收；含无 sink / sink 故障 / 作用域复位
    router.post("/agent/engine-events", agent_engine_events)
    # 异步节点：同一张图交给 AsyncEngine 与同步 Engine，看后者的静默出错
    router.post("/agent/engine-async", agent_engine_async)
    # 运行时上下文：节点从 runtime 取外部依赖，并证明它不进 state / 检查点
    router.post("/agent/engine-runtime", agent_engine_runtime)
    # 异步检查点存储：node_checkpoints 决定写不写；同步 store 构造期被拒
    router.post("/agent/engine-checkpoint", agent_engine_checkpoint)
    # 工具分层下发：常驻完整 schema / 延迟空壳，含激活与幂等
    router.post("/agent/tool-tiering", agent_tool_tiering)
    # 手写 Schema 工具：from_function 推不出来的两种症状 + from_schema 接进来
    router.post("/agent/tool-from-schema", agent_tool_from_schema)
    # 工具参数一凑齐就产出：真解析 SSE 分片，记录产出时点
    router.post("/agent/tool-incremental", agent_tool_incremental)
    # 模型韧性：多模型回退 / 空闲与总超时分开
    router.post("/agent/model-fallback", agent_model_fallback)
    router.post("/agent/model-idle-timeout", agent_model_idle_timeout)
    # 思考内容的解析、透出与回传
    router.post("/agent/model-reasoning", agent_model_reasoning)
    # 供应商私有参数透传（保留键不被覆盖 / None 丢弃）
    router.post("/agent/model-passthrough", agent_model_passthrough)
    # 工具名清洗与 base_url 规范化
    router.post("/agent/model-normalization", agent_model_normalization)
    router.post("/mcp/oauth", mcp_oauth)
    # 插件：列表（已装 + 示例）+ 真实装配（预检 + 回滚）
    router.get("/plugins", plugins_list)
    router.post(
        "/plugins/load",
        _readonly("插件安装（可执行任意代码）") if readonly_demo else plugins_load,
    )
    router.get("/admin/panel", admin_panel)
    # 会话池：统计（GET 无副作用）+ 借一条（看复用）+ 并发借 n 条（看上限）
    router.get("/session/stats", session_stats)
    router.post("/session/borrow", session_borrow)
    router.post("/session/burst", session_burst)
    # 上下文压缩：真跑 compress_history（含降级与缓存）
    # 运行时模型配置：让 /agent/run 走用户自己的模型（进程内存，重启即失效）
    router.get("/model/config", model_config_get)
    router.post("/model/config", _readonly("模型配置写入") if readonly_demo else model_config_set)
    router.add(
        "DELETE",
        "/model/config",
        _readonly("模型配置清除") if readonly_demo else model_config_clear,
    )
    router.post("/agent/run", agent_run)
    router.get("/chat/conversations", chat_conversations)
    router.post("/chat/conversations", chat_create)
    router.get("/chat/conversations/{conversation_id}/messages", chat_messages)
    router.post("/chat/conversations/{conversation_id}/turn", chat_turn)
    router.post("/agent/compress", agent_compress)
    # 上下文组装：真跑 ContextAssembler.build，调小 budget 看谁被丢
    router.post("/context/assemble", context_assemble)
    # 三项纯库能力的真实端点：结构化输出 / 响应缓存 / 文档解析
    router.post("/agent/structured", agent_structured)
    router.post("/model/cache", model_cache_demo)
    router.post("/knowledge/parse", knowledge_parse_demo)
    # 执行取消（Q-19）：真跑三节点图，取消后看 cancelled + 检查点 + 审计
    router.post("/run/cancel-demo", run_cancel_demo)
    # 检索式注入：真跑 recall_relevant（换个 query 命中另一条）
    router.post("/agent/recall", agent_recall)
    # 执行重放：录 / 放 / 未命中三步都真打，tape 真落盘
    router.post("/agent/replay", agent_replay)
    router.get("/agent/replay/tapes", agent_replay_tapes)
    # A 层：工具调用序列对比（四种分歧各一个场景）
    router.post("/agent/replay/sequence", agent_replay_sequence)
    # 审批中断全流程：真落检查点、真等批、真恢复，并证明同一批准只能执行一次
    router.post("/agent/resume", agent_resume)
    # 角色协作编排：真跑 App + app.group 节点（回显供应商）
    router.post("/app/orchestrate", app_orchestrate)
    # A2A：能力声明 + 标准 JSON-RPC 入口 + 场景化演示（四场景）
    router.get("/a2a/card", a2a_card)
    router.post("/a2a/rpc", a2a_rpc)
    router.get("/a2a/tasks", a2a_tasks_list)
    router.post("/a2a/demo", a2a_demo)
    # 连接器：入站（幂等）+ 出站（凭证/熔断）+ 复位熔断
    router.post("/connector/inbound", connector_inbound)
    router.post("/connector/send", connector_send)
    router.post("/connector/reset", connector_reset)
    router.get("/connector/stats", connector_stats)
    # MCP 三种传输：Streamable（新一代，推荐）与旧版 HTTP+SSE 并存
    mount_streamable(router, mcp, path="/mcp")
    mount_sse(router, mcp, sse_path="/sse", message_path="/messages")
    # 事件：GET /events 是真 SSE（scope event:subscribe），publish / stats 是面板
    # 的造数与观测入口。订阅用 mount_events 挂，发布自己写——发布是 demo 的便利，
    # 不是网关对外 API 的一部分（生产里事件由业务代码 publish）
    mount_events(router, events)
    # WS 面：同一个 EventGateway，同一条 seq 空间；只是编码与握手方式不同
    ws_router = WebSocketRouter()
    mount_events_ws(ws_router, events)
    ws_app = WebSocketAuth(WebSocketApp(ws_router), gateway)
    router.post("/events/publish", events_publish)
    router.get("/events/stats", events_stats)
    # 观测与审计：面板入口（默认关 → 打开 → 有数据 → 关掉 → 不再增长）
    router.get("/metrics/state", metrics_state)
    router.post("/metrics/hook", metrics_hook)
    router.post("/metrics/record", metrics_record)
    router.get("/audit/state", audit_state)
    router.post("/audit/emit", audit_emit)

    # ToolBridge 管理面板由 create_asgi_app 默认挂上（只读、内存仓库）——这里不再
    # 显式装配，正是要演示「SDK 使用者什么都不写，起服务就看到 /_tools」。
    # demo 是对外可达的演示服务，所以开写的事交给想在本机试的人自己去做。

    # state 先建出来：链要在 create_asgi_app 之后才能构造，而 /mw/chain 端点又要读它。
    # 用同一个 dict 传递，避免"先构造端点、后补状态"这种顺序耦合。
    demo_state: dict[str, Any] = {
        "meter": meter,
        "gateway": gateway,
        "models": models,
        "knowledge": knowledge,
        "memory": memory,
        "sandboxes": sandboxes,
        "sessions": sessions,
        "connector": connector,
        "events": events,
    }
    base = create_asgi_app(
        router=router,
        auth=gateway,
        # dev-token 必须匿名可达，否则面板无从拿到第一个 token
        public_paths=("/auth/dev-token",),
        state=demo_state,
        # demo 自己的参数错误映射成 400；不映射的话会落到默认的 500——
        # 「客户端传错了」和「服务端炸了」是两回事，混在一起会让排障方向完全错
        error_mapper=_map_demo_error,
        # WS 走单独的 ASGI app（认证方式不同：浏览器 WS 无法自定义请求头）
        websocket=ws_app,
        # 面板本身由 SDK 默认挂上；对外演示想让人直接打开，所以放行它的路径
        tool_admin_public=True,
    )
    # 中间件链：Trace / Idempotency / Audit 全局生效，统一响应**只包两个演示端点**。
    #
    # 为什么不全局包：统一响应是改对外契约的事（业务字段从顶层挪进 data），
    # 现有面板全部按原形状解析，一把开会让它们同时挂。宿主该按路径逐个接管。
    #
    # 这条链不装 Identity：ApexHttpApp 内部已经认证，再装一次就是验两次签、
    # 扣两次限流额度（MiddlewareChain 会拒绝共用 RateLimiter，但这里直接不装更省事）。
    chain: Any = MiddlewareChain(
        base,
        [
            TraceContextMiddleware(),
            IdempotencyMiddleware(),
            AuditMiddleware(),
            UnifiedResponseMiddleware(paths={"/mw/unified", "/mw/idempotent"}),
        ],
    )
    demo_state["middleware_chain"] = chain
    app: Any = chain
    return DemoBundle(
        app=app,
        gateway=gateway,
        knowledge=knowledge,
        memory=memory,
        policy=policy,
        ctx=app_ctx,
        mcp=mcp,
        meter=meter,
        metrics=metrics,
        audit=audit,
        models=models,
        router=router,
        sandboxes=sandboxes,
        plugins=plugins,
        sessions=sessions,
        connector=connector,
        events=events,
        tape_store=tape_store,
        a2a=a2a,
        agent=agent_demo,
        chat=chat,
        secret=resolved,
        websocket=ws_app,
        extractor=extractor,
    )


#: 预置语料：让面板一打开就有东西可搜。内容刻意围绕本项目——用户看到的第一条
#: 检索结果就是他正在读的这套设计，比塞一堆 lorem ipsum 有用。
SEED_DOCUMENTS = (
    (
        "apex-model-gateway",
        "模型网关设计",
        "## 路由\n路由表把调用方请求的名字映射到具体 provider。调用方不该知道供应商"
        "叫什么，换供应商时调用方代码不用动。\n\n"
        "## 配额\n配额按 token 计数，窗口与累计两档同时生效，任一超限即拒绝。"
        "配额是软上限：预检只知道已用多少，结算才知道本次用了多少。",
    ),
    (
        "apex-knowledge",
        "知识库设计",
        "## 切分\n默认按段落与标题切分，单段超长时才退化为带重叠的窗口。"
        "从句子中间硬切会让两个片段都不像原意。\n\n"
        "## 检索\n先向量粗召回，再关键词重排。关键词重排能救回型号名称这类"
        "向量不敏感的查询，比如区分 GPT-4 与 GPT-4o。",
    ),
    (
        "apex-checkpoint",
        "检查点与审批",
        "## 清理策略\n按线程保留最近若干版本，但有待审批中断的版本一个都不能删——"
        "恢复审批时要按版本号把检查点读回来。\n\n"
        "## 恢复\ncheckpoint_version 同时充当 fencing token，版本对不上说明状态"
        "已被推进，那条审批作废。",
    ),
)


#: 预置记忆：面板打开就能看到「按主体分域」的效果——同一个 ``key`` 在两个 user
#: 下取到不同值，比任何说明文字都直观。
SEED_MEMORIES = (
    ("user", "alice", "preference", "lang", {"v": "python"}, "用户偏好用 Python"),
    ("user", "alice", "fact", "city", {"city": "杭州"}, "用户住在杭州"),
    ("user", "bob", "preference", "lang", {"v": "java"}, "用户偏好用 Java"),
)


async def seed_demo(bundle: DemoBundle) -> int:
    """往知识库灌预置语料、往记忆灌预置条目，返回入库的块数。

    单独一个函数而不是塞进 ``build()``：``build`` 是同步的，而入库与写记忆
    要跑嵌入。在 ``build`` 里 ``asyncio.run`` 会在已有事件循环时炸——
    装配与写数据是两件事。
    """
    total = 0
    for doc_id, title, text in SEED_DOCUMENTS:
        result = await bundle.knowledge.ingest(Document(doc_id=doc_id, title=title, text=text))
        total += result.chunks
    for scope_type, scope_id, kind, key, value, text in SEED_MEMORIES:
        await bundle.memory.put(MemoryScope(scope_type, scope_id), kind, key, value, text=text)
    return total


def _enforce_public_limit(gateway: AuthGateway, request: Request) -> None:
    """公开端点绕过了认证，也就绕过了认证里的限流，得自己补一道。"""
    limiter = gateway.limiter
    if limiter is not None:
        limiter.allow(gateway.rate_key(None, ip=request.client_ip()))


def _integer_in_range(
    value: Any, name: str, low: int, high: int, *, default: int | None = None
) -> int:
    """把面板传来的数字收成范围内的整数。

    面板的输入是字符串，HTTP 的输入是任意 JSON —— 直接 ``int()`` 会在 ``"abc"``
    上抛 ValueError，落到默认映射里就成了 500。那会让「用户传错」看起来像「服务端炸了」，
    排障方向完全错。
    """
    if value is None or value == "":
        if default is None:
            raise _BadRequest(f"{name} 不能为空")
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise _BadRequest(f"{name} 必须是整数，当前 {value!r}") from None
    if not low <= parsed <= high:
        raise _BadRequest(f"{name} 必须在 {low}..{high}，当前 {parsed}")
    return parsed


def _sse_event(event: str, data: Any) -> bytes:
    """编一个 SSE 事件。

    格式是固定的三行加一个空行：``event:`` / ``data:`` / 空行。最后那个空行是
    分帧符**不是**排版——少了它，客户端会把两个事件读成一个。

    ``data`` 里不能有裸换行（SSE 用换行分帧），所以 JSON 一定要 ``dumps`` 过；
    直接拼 repr 出一个带换行的字符串，客户端会把它拆成两条 data 行。
    """
    body = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {body}\n\n".encode("utf-8")


#: 检索演示用的历史：**每轮内容不同**。
#:
#: 如果每轮都是同一句话（像压缩那边那样），任何 query 都会命中一堆，面板上就分不出
#: 「挑得准」与「乱捞一气」——而这恰恰是检索这个能力唯一值得验的东西。
_RECALL_SEED: tuple[tuple[str, str], ...] = (
    ("user", "知识库先按标题重排，别的重排以后再说。"),
    ("assistant", "已按标题重排。"),
    ("user", "合规要求：审计日志保留 90 天，不能短。"),
    ("assistant", "已记录：审计日志保留 90 天。"),
    ("user", "性能目标：压测跑满 200 并发，P99 小于 800ms。"),
    ("assistant", "已记录：200 并发 / P99 800ms。"),
    ("user", "发布流程：上线前过一次灰度，灰度满 24 小时。"),
    ("assistant", "已记录：灰度 24 小时。"),
    ("user", "回滚预案：出问题先切回上一版镜像。"),
    ("assistant", "已记录：回滚切上一版镜像。"),
    ("user", "文档：给每个面板补一段 why。"),
    ("assistant", "已记录：面板补 why。"),
)


def _recall_history(turns: int) -> list[Message]:
    """把 ``_RECALL_SEED`` 的前 ``turns`` 轮（每轮 user + assistant）拼成历史。"""
    picked = _RECALL_SEED[: max(turns * 2, 2)]
    return [
        Message.user(text) if role == "user" else Message.assistant(text) for role, text in picked
    ]


def _demo_history(turns: int) -> list[Message]:
    """造一段**可压**的对话：每轮 user 带约束，assistant 确认。

    刻意让 user 消息夹在中间：压缩的切分点只能落在 user 消息上（不能拆散
    ``assistant(tool_calls)`` 与随后的 ``tool``），所以历史里必须真有 user 消息，
    否则面板永远看到「找不到安全切分点」——那是输入造得不对，不是实现的问题。
    """
    history: list[Message] = []
    for index in range(1, turns + 1):
        history.append(Message.user(f"第 {index} 轮：继续按方案 A 推进，审计日志必须保留。"))
        history.append(Message.assistant(f"已按方案 A 处理第 {index} 轮，审计日志已保留。"))
    return history


def _jsonable_state(state: Mapping[str, Any]) -> dict[str, Any]:
    """把图状态转成能过 JSON 的形状。

    为什么需要：``Engine.run()`` 在节点是 ``async def`` 时会把节点返回的**协程对象**
    直接当成状态更新，那个值不可序列化。演示要如实展示这种「静默出错」，
    而不是让 ``json.dumps`` 在响应生成时先炸掉——那会把一个「算错了」的现场
    变成「500 报错」，两种症状完全不同。
    """
    out: dict[str, Any] = {}
    for key, value in dict(state).items():
        try:
            json.dumps(value)
        except (TypeError, ValueError):
            out[key] = f"<{type(value).__name__} 不可序列化>"
        else:
            out[key] = value
    return out


def _as_object(payload: Any) -> Mapping[str, Any]:
    if payload is None:
        return {}
    if not isinstance(payload, Mapping):
        raise _BadRequest(f"请求体应为 JSON 对象，当前是 {type(payload).__name__}")
    return payload


def _candidate_sandbox(name: str) -> Sandbox:
    """按名字造一个**未注册**的候选后端，只为探测它的可用性。

    参数取"常见默认值"而不是从配置读：候选探测回答的是"这台机器能不能跑这种隔离"，
    与具体业务参数无关。
    """
    if name == "docker":
        return DockerSandbox(
            image="python:3.11-slim",
            memory_bytes=256 * 1024 * 1024,
            cpu_seconds=5,
            pids_limit=32,
        )
    if name == "microvm":
        return MicroVMSandbox(["microvm-runner"])
    raise SandboxError(f"未知的候选后端 {name!r}（可选：docker、microvm）")


def _usage_dict(usage: Usage | None) -> dict[str, int]:
    """供应商没给 usage 时按 0 返回，而不是省略字段——省略会让调用方各自补默认值。"""
    if usage is None:
        return {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    return {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "total_tokens": usage.total_tokens,
    }


def _record(meter: Meter, request: Request, *, ok: bool) -> None:
    """按路由记一次用量。键用 ``METHOD path``，方便面板按端点看调用量。"""
    meter.record_usage(
        "http",
        f"{request.method} {request.path}",
        calls=1,
        ok=ok,
        tenant=getattr(request.principal, "tenant_id", None) or "",
        user=getattr(request.principal, "subject_id", None) or "",
    )


def _map_demo_error(exc: BaseException) -> Response:
    if isinstance(exc, _BadRequest):
        return Response.error(400, "bad_request", str(exc))
    # 策略拒绝是「你无权做这件事」，不是「你传错了」——404/400 会让调用方
    # 去查参数，而实际需要的是去申请权限
    if isinstance(exc, _Forbidden):
        return Response.error(403, "forbidden", str(exc))
    # 知识库这两类是「调用方传错了」：切分参数非法、查询为空。映射在 demo 而不是
    # adapters/http —— 那是通用 HTTP 层（L0），不该认识业务模块的错误类型
    if isinstance(exc, (ChunkingError, EmptyQueryError)):
        return Response.error(400, exc.code, str(exc))
    # 记忆的错误同属「调用方传错了」：scope 非法、value 不可序列化、版本冲突
    if isinstance(exc, MemoryError):
        return Response.error(400, exc.code, str(exc))
    # 连接器同理：缺 external_id、通道名拼错——都是请求写错了，不是运行期故障
    if isinstance(exc, ConnectorError):
        return Response.error(400, "bad_request", str(exc))
    # 事件网关的入参错误（topic 不在白名单、Last-Event-ID 非法）同样是「你传错了」；
    # 它们继承 ValueError，不单列的话会落到下面的默认 500
    if isinstance(exc, EventGatewayError):
        return Response.error(400, "bad_request", str(exc))
    # 审计事件不合契约（action 不在清单 / outcome 不在闭集）是「你传错了」
    if isinstance(exc, AuditContractError):
        return Response.error(400, exc.code, str(exc))
    # 细粒度权限：403 才是"你没这个 capability"；503 表示策略源挂了（可重试，
    # 与"没权限"必须分开——否则一次存储故障会被误判成用户权限不足）
    if isinstance(exc, InsufficientCapabilityError):
        return Response.error(403, exc.code, str(exc))
    if isinstance(exc, PolicyUnavailableError):
        return Response.error(503, exc.code, str(exc))
    # 执行重放的未命中：是「这条请求不在 tape 里」（请求与固件不匹配），不是服务端故障。
    # 映射成 400 而不是 500：调用方需要看到「去重录一条」，而 500 会把人引向查日志。
    # 预算不够 / 入参不合法：都是「调用方给的参数不合适」，不是服务端故障。
    # 500 会把人引向查日志，而这里该做的是调大 max_steps 或修输入
    # 会话相关：不存在与越权共用 404（403 等于承认「存在但无权」，可被枚举）
    if isinstance(exc, ConversationNotFoundError):
        return Response.error(404, exc.code, str(exc))
    if isinstance(exc, ChatInvalidError):
        return Response.error(400, exc.code, str(exc))
    if isinstance(exc, AgentBudgetExceededError):
        return Response.error(400, "AGENT_BUDGET_EXCEEDED", str(exc))
    if isinstance(exc, AgentInputError):
        return Response.error(400, "AGENT_INPUT_INVALID", str(exc))
    if isinstance(exc, TapeMissError):
        return Response.error(400, "TAPE_MISS", str(exc))
    return map_error(exc)
