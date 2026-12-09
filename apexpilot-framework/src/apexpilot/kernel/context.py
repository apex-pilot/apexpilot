"""实例上下文 ``AppContext``——一进程多实例隔离的唯一载体。

**核心结论**：所有可变共享状态都挂在 ``AppContext`` 上，内核里**不允许**
出现任何模块级或 class 级可变状态（``_app = None`` / ``_registry = {}`` 之类一律禁止）。
因此“两个 app 互不干扰”不靠约定，而是结构上做不到互相污染：两个 ``AppContext`` 实例
的每个容器属性都是各自 ``__init__`` 里新建的对象。

六项隔离（每项都写明隔离判定的证伪方式）

**事件总线**　A 订阅 ``x``、B 不订阅；A 发布 ``x`` → B 的处理器**零调用**。
实现：每个 app 一份 ``EventBus`` 实例，处理器列表挂在实例上，没有模块级 registry。

**工具注册表**　A 注册 ``tools.search``、B 也注册同名 → 互不覆盖，各自解析到自己那份；
**同一 app 内重名直接拒绝**（``DuplicateToolError``），取"拒绝"而非"静默覆写"，
避免一个插件的工具悄悄顶掉另一个。

**策略**　A 的 policy 判定只读自身配置（policy 实例持有 ``app_id``），不读取 B 的配置。

**任务队列**　A 入队的任务不被 B 消费（队列实例归属 app，无共享队列）。

**会话池**　``session_provider`` 由宿主按 app 注入；A 关闭只释放 A 的，
**A shutdown 不影响 B**。

**模型缓存**　每 app 一份独立 ``model_cache`` dict。缓存键含 ``app_id`` 与每 app 一份对象
两种做法都满足隔离，这里取后者，更彻底。

**不隔离的边界**：

- **进程级资源归宿主**：监听端口、socket、事件循环、线程池/进程池、信号处理、
  根 logger 的 handlers 与 level —— SDK 一律不抢占、不重置、不关闭。
- **日志器命名空间共用**：``logging.getLogger("apexpilot.<app_name>")`` 是进程级
  注册表，同 ``app_name`` 的两个 app 会共用同一个 ``Logger`` 对象；隔离体现在记录上的
  ``app_id`` 字段（见 ``kernel/logging.py``），而不是各有一份 logger。
- **显式共享的注入对象**：宿主把**同一个** session provider / policy 实例注给两个 app 时，
  那是宿主的选择，SDK 不做防御性复制（复制会让宿主的连接池语义失真）。

实现归属：``EventBus`` 的实现已迁到 ``kernel/event.py``（持久化 + 重放 + 死信），
本文件只保留“每个 app 一份实例”的装配方式；``ToolRegistry`` 暂留在本文件。
迁动时**保持了“实例持有状态”**这一条：处理器列表挂在实例上，没有模块级单例。
"""

from __future__ import annotations

import re
import threading
from typing import Any, Callable, Mapping, Optional, Protocol, runtime_checkable

from .errors import AppStateError, DuplicateToolError, ToolNotFoundError
from .event import EventBus
from .logging import get_logger
from .module import ModuleRegistry
from .policy import PolicyEngine, Principal
from .scheduler import Scheduler
from .settings import Settings
from .trace import Metrics, Tracer

#: 策略类型的唯一实现就是 :class:`apexpilot.kernel.policy.PolicyEngine`。
#: 保留 ``Policy`` 这个名字只是让旧的导入路径继续有效——不另建第二份实现，
#: 避免出现两套判定逻辑（一份被业务用、一份被测试用）。
Policy = PolicyEngine

__all__ = (
    "AppContext",
    "EventBus",
    "ToolRegistry",
    "Policy",
    "TaskQueue",
    "SessionProvider",
)


def _require_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 必须是非空字符串，当前为 {value!r}")
    return value.strip()


#: 工具 id 必须是 ``<命名空间>.<名称>``：命名空间标注来源（内置 / 模块 / 插件 / MCP），
#: 名称内部允许再分一级。冒号只出现在命名空间后，用来标来源类型。
_TOOL_ID_RE = re.compile(
    r"^(?P<namespace>[A-Za-z0-9_-]+(?::[A-Za-z0-9_-]+)?)"
    r"\.(?P<name>[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)$"
)


def split_tool_id(tool_id: str) -> tuple[str, str]:
    """把工具 id 拆成 ``(命名空间, 名称)``，形态不对直接报错。

    命名空间不可自定义、也不能省略：省略后内置工具、模块工具、插件工具、外部 MCP
    工具全挤在一个平坦名字空间里，重名只能靠约定避让，装插件时必然撞名。
    """
    key = _require_text(tool_id, "tool_id")
    matched = _TOOL_ID_RE.match(key)
    if matched is None:
        raise ValueError(
            f"工具 id 必须形如 '<命名空间>.<名称>'（例：builtin.web.search、"
            f"module:knowledge.search、mcp:browser.navigate），当前为 {key!r}"
        )
    return matched.group("namespace"), matched.group("name")


#: 函数名上限。OpenAI 规范是 ``^[a-zA-Z0-9_-]{1,64}$``，DeepSeek 等严格实现会 400。
TOOL_NAME_MAX = 64

#: 除字母数字下划线连字符外一律替换掉。中文、空格、斜杠、emoji 都会让严格实现报错。
_TOOL_NAME_ILLEGAL = re.compile(r"[^a-zA-Z0-9_-]")


def flatten_tool_name(tool_id: str) -> str:
    """把工具 id 压成模型 API 能接受的函数名。

    先按约定映射 ``:`` → ``_``、``.`` → ``__``（便于人工辨认来源），再按供应商的
    硬约束清洗：

    - 非法字符（中文、空格、斜杠、emoji）→ ``_``
    - 清完只剩下划线 → ``tool``
    - 数字开头 → 补 ``tool_`` 前缀（OpenAI / DeepSeek 要求首字符是字母）
    - 截断到 64 字符

    **补前缀必须在截断之前**。反过来（先截断再补）会让 64 字符的数字开头名变成
    69 字符，撞穿 ``{1,64}`` 硬校验，严格实现的供应商直接 400。

    映射不可逆（名称里本来就可以有下划线），反向还原靠
    :meth:`ToolRegistry.alias_map` 的映射表，不要用字符串替换反推。
    """
    flat = _require_text(tool_id, "tool_id").replace(":", "_").replace(".", "__")
    flat = _TOOL_NAME_ILLEGAL.sub("_", flat)
    if not flat or not flat.strip("_"):
        return "tool"
    if flat[0].isdigit():
        flat = "tool_" + flat
    return flat[:TOOL_NAME_MAX]


# -------------------------------------------------------------------- 工具注册表
class ToolRegistry:
    """最小工具注册表：注册 / 查重 / 列举，**归属单个 app**。

    重名策略（取“拒绝”）：同一 app 内重复注册同名工具抛
    :class:`~apexpilot.kernel.errors.DuplicateToolError`，不静默覆写——
    静默覆写会让“谁最终生效”不可推断，也让热插拔模块互相踩。
    不同 app 之间同名工具互不影响。

    覆盖只能显式声明（``register(..., override=True)``，模块通过 manifest 的
    ``overrides`` 声明意图）：被覆盖的实现降级为“隐藏”，对模型不可见但仍可通过
    :meth:`hidden` 直接调用，避免老调用方硬崩；未声明的同名仍然报错，不做
    “后注册者胜”——注册顺序不是可推断的规则。
    """

    __slots__ = ("_app_id", "_tools", "_hidden", "_lock")

    def __init__(self, app_id: str = "") -> None:
        self._app_id = app_id
        self._tools: dict[str, Callable[..., Any]] = {}
        self._hidden: dict[str, Callable[..., Any]] = {}
        self._lock = threading.RLock()

    @property
    def app_id(self) -> str:
        """本注册表归属的 app。"""
        return self._app_id

    def register(
        self, name: str, fn: Callable[..., Any], *, override: bool = False
    ) -> Callable[..., Any]:
        """注册工具；返回原函数，可直接当装饰器用（见 :meth:`tool`）。

        :param override: 显式声明这是对既有工具的覆盖。未声明时同名直接报错。
        :raises ValueError: id 缺少命名空间或形态不对
        :raises DuplicateToolError: 同名已存在且未声明 override
        """
        key = _require_text(name, "name")
        # 命名空间是来源的客观标注，不是注册者可省可选的修饰
        split_tool_id(key)
        if not callable(fn):
            raise TypeError("fn 必须可调用")
        with self._lock:
            if key in self._tools:
                if not override:
                    raise DuplicateToolError(
                        f"工具 {key!r} 已在本 app 注册（app_id={self._app_id!r}）；"
                        "同名取拒绝策略，如需覆盖请显式声明 override"
                    )
                self._hidden[key] = self._tools[key]
            self._tools[key] = fn
        return fn

    def tool(self, name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """装饰器形态：``@registry.tool("tools.search")``。"""

        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            return self.register(name, fn)

        return decorator

    def hidden(self, name: str) -> Optional[Callable[..., Any]]:
        """取被覆盖掉的旧实现；没有则返回 ``None``。"""
        with self._lock:
            return self._hidden.get(name)

    def hidden_names(self) -> tuple[str, ...]:
        """被覆盖的 id（对模型不可见，但仍可直接调用）。"""
        with self._lock:
            return tuple(self._hidden)

    def alias_map(self) -> dict[str, str]:
        """扁平名 -> 工具 id 的映射，给模型工具表用。

        扁平化规则不可逆（见 :func:`flatten_tool_name`），所以反向还原只能查这张表。
        """
        with self._lock:
            return {flatten_tool_name(name): name for name in self._tools}

    def check_conflicts(self) -> list[str]:
        """启动期冲突检查，返回问题清单（空列表=通过）。

        查的是“扁平化之后”才暴露的撞名：``a.b_c`` 与 ``a_b.c`` 形态不同，压成
        模型函数名却都是 ``a_b__c``。这种冲突在注册时看不出来，只能整体查一遍。
        """
        problems: list[str] = []
        by_flat: dict[str, list[str]] = {}
        with self._lock:
            names = tuple(self._tools)
        for name in names:
            by_flat.setdefault(flatten_tool_name(name), []).append(name)
        for flat, ids in sorted(by_flat.items()):
            if len(ids) > 1:
                problems.append(
                    f"工具 id {', '.join(sorted(ids))} 压成模型函数名后都是 {flat!r}，"
                    "请改名避免歧义"
                )
        return problems

    def get(self, name: str) -> Callable[..., Any]:
        """取工具；未注册抛 :class:`~apexpilot.kernel.errors.ToolNotFoundError`。"""
        key = _require_text(name, "name")
        with self._lock:
            fn = self._tools.get(key)
        if fn is None:
            raise ToolNotFoundError(f"工具 {key!r} 未注册（app_id={self._app_id!r}）")
        return fn

    def find(self, name: str) -> Optional[Callable[..., Any]]:
        """取工具，未注册返回 ``None``（需要“有无”判断时用，不必捕异常）。"""
        with self._lock:
            return self._tools.get(name)

    def has(self, name: str) -> bool:
        with self._lock:
            return name in self._tools

    def unregister(self, name: str) -> bool:
        """移除可见工具；若有被它覆盖的旧实现，旧实现**恢复为可见**。

        恢复而不是一并丢弃：覆盖者通常是插件，卸载插件不应当连带删掉内置实现。
        """
        with self._lock:
            removed = self._tools.pop(name, None) is not None
            previous = self._hidden.pop(name, None)
            if previous is not None:
                self._tools[name] = previous
            return removed

    def names(self) -> tuple[str, ...]:
        """已注册工具名（按注册顺序）。"""
        with self._lock:
            return tuple(self._tools)

    def items(self) -> tuple[tuple[str, Callable[..., Any]], ...]:
        with self._lock:
            return tuple(self._tools.items())

    def clear(self) -> int:
        with self._lock:
            count = len(self._tools)
            self._tools.clear()
            self._hidden.clear()
            return count

    def snapshot(self) -> dict[str, Any]:
        """当前全部内部状态的快照，供“装配失败整批回滚”用。

        为什么不是“回滚时逐个 ``unregister``”：那要求调用方**知道装了什么**，而插件
        的 ``register(app)`` 是任意代码，可以在声明的 ``TOOLS`` 之外自己注册。回滚不能
        建立在“猜对方做了什么”之上。

        快照形状不对外承诺（是个内部 dict），只能用 ``snapshot()`` 的返回值原样传回
        :meth:`restore`，不要自己拼。
        """
        with self._lock:
            return {"tools": dict(self._tools), "hidden": dict(self._hidden)}

    def restore(self, snapshot: Mapping[str, Any]) -> None:
        """把状态整体还原到某个快照。

        整体替换而不是逐项撤销：``_tools`` 与 ``_hidden`` 必须同时退回去，只退其中
        一个会让“被覆盖的旧实现”丢掉或重复出现。
        """
        tools = snapshot.get("tools")
        hidden = snapshot.get("hidden")
        if not isinstance(tools, dict) or not isinstance(hidden, dict):
            raise ValueError("快照格式不对：只能传 ToolRegistry.snapshot() 的返回值")
        with self._lock:
            self._tools = dict(tools)
            self._hidden = dict(hidden)

    def __len__(self) -> int:
        with self._lock:
            return len(self._tools)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and self.has(name)

    def __repr__(self) -> str:
        return f"ToolRegistry(app_id={self._app_id!r}, tools={self.names()!r})"


# ---------------------------------------------------------------------- 任务队列
class TaskQueue:
    """占位：后台任务队列，进程内 FIFO，归属单个 app。

    只做到“能证明 A 的任务不被 B 消费”为止：不做持久化、不做重试、不做定时调度、
    不做并发消费。替换为内核调度器时保持“队列实例归属 app”。
    """

    __slots__ = ("_app_id", "_items", "_lock")

    def __init__(self, app_id: str = "") -> None:
        self._app_id = app_id
        self._items: list[Any] = []
        self._lock = threading.Lock()

    @property
    def app_id(self) -> str:
        return self._app_id

    def submit(self, task: Any) -> int:
        """入队；返回入队后的队列深度。"""
        if task is None:
            raise ValueError("task 不能为 None")
        with self._lock:
            self._items.append(task)
            return len(self._items)

    def take(self) -> Optional[Any]:
        """出队（先进先出）；空队列返回 ``None``。"""
        with self._lock:
            if not self._items:
                return None
            return self._items.pop(0)

    def depth(self) -> int:
        with self._lock:
            return len(self._items)

    def clear(self) -> int:
        with self._lock:
            count = len(self._items)
            self._items.clear()
            return count

    def __len__(self) -> int:
        return self.depth()

    def __repr__(self) -> str:
        return f"TaskQueue(app_id={self._app_id!r}, depth={self.depth()})"


# ------------------------------------------------------------------------ 会话池
@runtime_checkable
class SessionProvider(Protocol):
    """会话 / 连接池提供者接口。实现在 adapters，内核只依赖协议。

    不提供实现；宿主可通过 ``create_app(settings, session_provider=...)`` 注入，
    一个 app 一份，A 关闭不释放 B 的连接。
    """

    def session(self) -> Any:  # pragma: no cover - 协议声明
        """返回会话对象（通常是上下文管理器）。"""
        ...


# --------------------------------------------------------------------------- 容器
class AppContext:
    """一个 app 实例的全部可变状态容器。

    禁止事项（违反即返工）：

    - 不得在此类上定义 **class 级**可变属性（含可变默认值、类变量 dict）；
    - 不得到模块顶层放 ``_registry = {}`` / ``_current_app = None`` 之类的全局；
    - 不得把 ``app_id`` / ``settings`` 当作可随意改写的字段（已做成只读 property）。

    两个 ``AppContext`` 实例的所有容器属性（``event_bus`` / ``tool_registry`` /
    ``policy`` / ``task_queue`` / ``model_cache`` / ``tracer`` / ``metrics`` /
    ``modules``）都是各自独立的实例或对象。
    """

    # 只声明属性名，不设任何默认值：__slots__ 让“随手加个类变量”这种脏改直接报错
    __slots__ = (
        "_app_id",
        "_settings",
        "event_bus",
        "tool_registry",
        "policy",
        "task_queue",
        "tracer",
        "metrics",
        "modules",
        "storage",
        "session_provider",
        "model_cache",
        "logger",
        "scheduler",
    )

    def __init__(
        self,
        *,
        app_id: str,
        settings: Settings,
        event_bus: Optional[EventBus] = None,
        tool_registry: Optional[ToolRegistry] = None,
        policy: Optional[PolicyEngine] = None,
        task_queue: Optional[TaskQueue] = None,
        tracer: Optional[Tracer] = None,
        metrics: Optional[Metrics] = None,
        modules: Optional[ModuleRegistry] = None,
        storage: Any = None,
        session_provider: Optional[SessionProvider] = None,
        model_cache: Optional[dict[Any, Any]] = None,
        logger: Any = None,
        scheduler: Optional[Scheduler] = None,
    ) -> None:
        self._app_id = _require_text(app_id, "app_id")
        if not isinstance(settings, Settings):
            raise TypeError(f"settings 必须是 Settings 实例，当前为 {type(settings).__name__}")
        self._settings = settings

        # 每个容器都在实例上新建——这是六项隔离的根源
        self.event_bus = event_bus if event_bus is not None else EventBus(self._app_id)
        self.tool_registry = (
            tool_registry if tool_registry is not None else ToolRegistry(self._app_id)
        )
        self.policy = policy if policy is not None else PolicyEngine(self._app_id)
        self.task_queue = task_queue if task_queue is not None else TaskQueue(self._app_id)
        self.tracer = tracer if tracer is not None else Tracer(self._app_id)
        self.metrics = metrics if metrics is not None else Metrics()
        self.modules = modules if modules is not None else ModuleRegistry()
        self.storage = storage  # 默认 None；未注入时调用方看到 StorageNotConfiguredError
        self.session_provider = session_provider  # 默认 None，由宿主注入
        self.model_cache = model_cache if model_cache is not None else {}
        self.logger = logger if logger is not None else get_logger(self)
        # 每个 app 一个调度器实例：定时任务跟着「app 即租户」的边界走。
        # 默认是空调度器——没有任务、不起线程，不占任何资源。
        self.scheduler = scheduler if scheduler is not None else Scheduler()

    # ---------------------------------------------------------------- 只读属性
    @property
    def app_id(self) -> str:
        """实例唯一标识（多实例隔离的键）。"""
        return self._app_id

    @property
    def settings(self) -> Settings:
        """本实例的不可变配置。"""
        return self._settings

    # ------------------------------------------------------------ 租户拓扑（Q-12）
    @property
    def isolation(self) -> str:
        """当前 app 的租户拓扑：``isolated`` 或 ``shared``。"""
        return self._settings.isolation.strip().lower()

    def tenant_key(self, principal: Principal | None = None) -> str:
        """取当前请求的分域键：``shared`` 用主体租户，``isolated`` 用 app_id。

        这是 Q-12 两种拓扑的收敛点——业务代码不必写 ``if isolation == "shared"``：
        ``shared`` 下的那个分支会出现在几十个地方，而漏写一处就是串数据。
        收敛成一个函数后，「漏写」不可能发生。::

            scope = MemoryScope("tenant", ctx.tenant_key(principal))

        :param principal: 当前请求的发起方；``isolated`` 拓扑下不传也行

        **``shared`` 下不返回空串**：空串会变成一张所有租户共享的表，那是这种
        设计能造成的最坏结果。宁可直接报错。
        """
        if self.isolation != "shared":
            return self._app_id
        if principal is None:
            raise AppStateError(
                "isolation=shared 时 tenant_key() 必须传入 principal："
                "租户来自请求身份，app 级上下文里没有这个信息"
            )
        tenant_id = principal.tenant_id
        if not tenant_id or not tenant_id.strip():
            raise AppStateError(
                f"主体 {principal.subject_id} 没有 tenant_id，无法定位租户分域："
                "shared 拓扑下这必须由认证层保证，不能退回空串"
            )
        return tenant_id.strip()

    # ------------------------------------------------------------------ 展示
    def describe(self) -> dict[str, Any]:
        """诊断用的结构快照（不含敏感值，db_url 已脱敏）。"""
        return {
            "app_id": self._app_id,
            "settings": self._settings.redacted(),
            "event_topics": self.event_bus.topics(),
            "tools": self.tool_registry.names(),
            "task_depth": self.task_queue.depth(),
            "has_session_provider": self.session_provider is not None,
            "model_cache_size": len(self.model_cache),
        }

    def __repr__(self) -> str:
        return (
            f"AppContext(app_id={self._app_id!r}, app_name={self._settings.app_name!r}, "
            f"env={self._settings.env!r})"
        )
