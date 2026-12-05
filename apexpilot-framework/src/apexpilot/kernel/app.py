"""``create_app`` 工厂与 ``App`` 生命周期外壳。 的四条硬要求（违反即返工）：

1. **惰性**：``create_app`` 只构建对象图——不启动服务、不连数据库、不读环境变量、
   不注册信号处理、不改根 logger；因此可以在同一进程里安全地调用多次。
2. **多实例**：每次都新建 ``AppContext`` 与全部容器对象，实例之间没有任何共享可变状态。
3. **不 import 业务模块**：本文件只 import 内核自身；能力模块（agentkit/gateway/adapters/
   modules）由宿主在 /自行装配，内核不认识它们。这也是“关掉模块仍能启动”的前提。
4. **不把 fastapi 放进强制依赖**：只有 ``fastapi`` 可 import 时才创建 ``App.router``，
   否则 ``router is None`` 且**不报错**——Embedded 形态（宿主自带 HTTP 框架）必须成立。
   注意：``fastapi`` 只在 :func:`_build_http_router` 函数体内 import，
   模块顶层没有任何第三方 import。

生命周期：``startup()`` / ``shutdown()`` 在 里只做状态标记与资源释放占位
（不启监听端口、不建连接池）。后续会把真实的 lifespan 挂在这里，并把 module manifest
的依赖闭包校验接进 startup。
"""

from __future__ import annotations

import uuid
from typing import Any, Optional

from .abi import SUPPORTED_ABI, audit_supported_majors, check_compat, parse_abi
from .context import AppContext
from .errors import AbiIncompatibleError, AppStateError, DuplicateToolError
from .settings import Settings

__all__ = ("App", "create_app")

#: ``create_app`` 接受的显式选项。白名单制：拼错的选项直接报错，不静默吞掉。
_KNOWN_OPTS = frozenset(
    {
        "app_id",
        "event_bus",
        "tool_registry",
        "policy",
        "task_queue",
        "session_provider",
        "model_cache",
        "logger",
        "router",
        "use_http",
    }
)


class App:
    """一个 app 实例。持有上下文并管理生命周期，不含业务逻辑。

    典型用法（嵌入式）：

        app = create_app(Settings(app_name="demo", env="test"))
        app.startup()
        try:
            ...
        finally:
            app.shutdown()

    也支持 ``with create_app(...) as app:`` —— ``__enter__`` 调 startup，
    ``__exit__`` 调 shutdown。
    """

    __slots__ = ("_ctx", "_router", "_started", "_shutdown_done")

    def __init__(self, ctx: AppContext, router: Any = None) -> None:
        self._ctx = ctx
        self._router = router
        self._started = False
        self._shutdown_done = False

    # ------------------------------------------------------------------ 属性
    @property
    def ctx(self) -> AppContext:
        """实例上下文（全部可变状态的唯一载体）。"""
        return self._ctx

    @property
    def router(self) -> Any:
        """HTTP 路由容器：装了 ``fastapi`` 时是 ``FastAPI`` 实例，否则是 ``None``。"""
        return self._router

    @property
    def is_started(self) -> bool:
        return self._started

    @property
    def is_shutdown(self) -> bool:
        return self._shutdown_done

    # -------------------------------------------------------------- 生命周期
    def startup(self) -> "App":
        """先做启动前校验（ABI 、工具冲突），通过后才标记启动并返回自身（不做 IO；幂等）。

        校验失败时 ``is_started`` 保持 False：拒载是原子的，不会出现“已启动但半个
        模块不可用”的半死状态。

        :raises AbiIncompatibleError: 有模块声明的 ABI 与宿主不兼容
        :raises DuplicateToolError: 工具有冲突（含压成模型函数名后才暴露的撞名）
        :raises AppStateError: 该 app 已经 shutdown（不允许原地复活，避免半死状态）
        """
        if self._shutdown_done:
            raise AppStateError(f"app {self._ctx.app_id!r} 已 shutdown，不能再次 startup")
        if self._started:
            return self
        self._preflight()
        self._started = True
        self._ctx.logger.info("app startup: %s", self._ctx.describe())
        return self

    def _preflight(self) -> None:
        """启动前把所有“到了运行期才爆”的问题一次查完。

        分三类：保留期声明自洽、模块 ABI 能否装载、工具命名冲突。全部是内存计算，
        不碰网络与磁盘——启动快且失败信息完整，免得“改了 A 才发现 B 也不行”。
        """
        problems = audit_supported_majors()
        if problems:
            raise AbiIncompatibleError(
                f"ABI 保留期声明自相矛盾（app_id={self._ctx.app_id!r}）：\n  "
                + "\n  ".join(problems)
            )

        # 宿主 ABI 的唯一来源是代码常量；配置只能“声明”它，不能改出“声称支持但
        # 实际没实现”的状态，所以两者不一致就是拒绝启动
        try:
            declared = parse_abi(self._ctx.settings.abi_version)
        except ValueError as exc:
            raise AbiIncompatibleError(
                f"配置里的 abi_version 不合法（app_id={self._ctx.app_id!r}）：{exc}"
            ) from exc
        if declared != SUPPORTED_ABI:
            raise AbiIncompatibleError(
                f"配置声明的 abi_version {self._ctx.settings.abi_version!r} 与本宿主实际实现的 "
                f"ABI {SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]} 不一致（app_id={self._ctx.app_id!r}）；"
                "宿主 ABI 只能由代码常量决定，请改配置而不是改常量"
            )

        rejected: list[str] = []
        for manifest in self._ctx.modules.all_manifests():
            compat = check_compat(manifest.abi)
            if not compat.ok:
                rejected.append(f"模块 {manifest.id}：\n{compat.message}")
            elif compat.deprecated:
                self._ctx.logger.warning(
                    "模块 %s 使用了已弃用的 ABI：%s", manifest.id, manifest.abi
                )
        if rejected:
            raise AbiIncompatibleError(
                f"有 {len(rejected)} 个模块因 ABI 不兼容被拒载（app_id={self._ctx.app_id!r}）：\n\n"
                + "\n\n".join(rejected)
            )

        conflicts = self._ctx.tool_registry.check_conflicts()
        if conflicts:
            raise DuplicateToolError(
                f"工具命名冲突（app_id={self._ctx.app_id!r}）：\n  " + "\n  ".join(conflicts)
            )

        # 声明了要覆盖却找不到目标，通常是 id 写错：这种错只能整表比对才能发现
        known = set(self._ctx.tool_registry.names()) | set(self._ctx.tool_registry.hidden_names())
        unknown_targets: list[str] = []
        for manifest in self._ctx.modules.all_manifests():
            for target in manifest.overrides:
                if target not in known:
                    unknown_targets.append(f"模块 {manifest.id} 声明覆盖 {target}，但该工具不存在")
        if unknown_targets:
            raise DuplicateToolError(
                f"overrides 声明与实际情况不一致（app_id={self._ctx.app_id!r}）：\n  "
                + "\n  ".join(unknown_targets)
            )

    def shutdown(self) -> None:
        """释放本实例占用的资源（幂等，且**只影响自己**）。

        只清理归属本 app 的容器：事件订阅、任务队列、模型缓存、定时任务。
        进程级资源（端口、根 logger、事件循环、信号）一律不碰——那是宿主的。
        """
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self._started = False
        subscriptions = len(self._ctx.event_bus)
        self._ctx.event_bus.clear()
        dropped = self._ctx.task_queue.clear()
        cached = len(self._ctx.model_cache)
        self._ctx.model_cache.clear()
        # 停掉本 app 的调度线程并清空任务：不停的话 shutdown 之后定时任务还在跑，
        # 而它依赖的存储可能已经释放了。
        self._ctx.scheduler.stop()
        self._ctx.scheduler.clear()
        self._ctx.logger.info(
            "app shutdown: app_id=%s subscriptions=%d tasks=%d cache_entries=%d",
            self._ctx.app_id,
            subscriptions,
            dropped,
            cached,
        )

    # ------------------------------------------------------------- 上下文管理
    def __enter__(self) -> "App":
        return self.startup()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.shutdown()

    def __repr__(self) -> str:
        return (
            f"App(app_id={self._ctx.app_id!r}, app_name={self._ctx.settings.app_name!r}, "
            f"started={self._started}, router={'yes' if self._router is not None else 'none'})"
        )


def _build_http_router(ctx: AppContext) -> Any:
    """按需构建 HTTP 路由容器：``fastapi`` 不在 → 返回 ``None``（不报错、不告警失败）。

    函数体内 import 是刻意的：让 ``import apexpilot.kernel.app`` 在无 fastapi 的环境里
    也零第三方依赖。这里只建对象，不 accept 端口。
    """
    try:
        from fastapi import FastAPI  # noqa: PLC0415 - 惰性导入是硬约束
    except ImportError:  # 未装可选 extra http：Embedded 形态继续可用
        ctx.logger.debug("未安装 fastapi，App.router=None（可嵌入形态）")
        return None

    router = FastAPI(
        title=ctx.settings.app_name,
        version=ctx.settings.abi_version,
        debug=ctx.settings.debug,
    )

    @router.get("/_kernel/healthz", tags=["kernel"])
    def _kernel_healthz() -> dict[str, Any]:
        """内核级健康探针：一眼看出“哪个 app 答的”，多实例排查用。"""
        return {
            "app_id": ctx.app_id,
            "app_name": ctx.settings.app_name,
            "env": ctx.settings.env,
            "abi_version": ctx.settings.abi_version,
        }

    return router


def create_app(settings: Settings, **opts: Any) -> App:
    """构建一个 app 实例（只构建对象图，无任何 IO / 环境依赖）。

    :param settings: 配置；进来第一件事就是 ``validate()``（fail-fast）
    :param opts: 白名单选项，未知选项抛 ``TypeError``

        - ``app_id``：显式指定实例 id（默认 ``<app_name>-<12位随机>``）
        - ``event_bus`` / ``tool_registry`` / ``policy`` / ``task_queue`` / ``model_cache``：
          注入自定义实现（宿主或测试用）；不传则新建独立实例
        - ``session_provider``：会话池提供者，默认 ``None``
        - ``logger``：注入宿主 logger，默认按 ``settings`` 构建
        - ``router``：直接注入已有的 FastAPI / APIRouter（宿主自带 HTTP 时用），
          显式传入即不再尝试 import fastapi
        - ``use_http``：``False`` 时强制 ``router=None``（默认 ``True`` = 装了就用）
    :return：class:`App`（未启动状态）
    :raises SettingsError: 配置不合法（空 app_name / 非法 env / prod+debug 等）
    :raises TypeError: 传了未知选项
    """
    unknown = sorted(set(opts) - _KNOWN_OPTS)
    if unknown:
        raise TypeError(f"create_app 收到未知选项 {unknown}；可用选项 {sorted(_KNOWN_OPTS)}")

    if not isinstance(settings, Settings):
        raise TypeError(f"settings 必须是 Settings 实例，当前为 {type(settings).__name__}")
    validated = settings.validate()

    app_id = opts.get("app_id") or f"{validated.app_name}-{uuid.uuid4().hex[:12]}"

    # 先造一个不带 logger 的上下文占位不可行：AppContext 需要 app_id/settings 才能建 logger，
    # 所以这里按“先 context、后 router”的顺序构建，logger 由 AppContext 内部装配。
    ctx = AppContext(
        app_id=app_id,
        settings=validated,
        event_bus=opts.get("event_bus"),
        tool_registry=opts.get("tool_registry"),
        policy=opts.get("policy"),
        task_queue=opts.get("task_queue"),
        session_provider=opts.get("session_provider"),
        model_cache=opts.get("model_cache"),
        logger=opts.get("logger"),
    )

    router: Optional[Any] = opts.get("router")
    if router is None and opts.get("use_http", True):
        router = _build_http_router(ctx)

    return App(ctx, router)
