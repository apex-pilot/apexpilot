"""插件加载器：把「装配」做成一次可预检、可回滚的事务。

插件契约已经存在（``apex plugin new`` 生成、``apex contract`` 验收）：包暴露
``MANIFEST`` / ``TOOLS`` / ``register(app)`` 三个成员。本模块补的是**加载器**，
不重新定义契约。

四个判断点（见 ``docs/实施/P3-插件运行时规格.md``）：

1. **零残留靠「预检 + 快照回滚」**。``register(app)`` 是插件作者写的代码，直接改
   宿主状态；中途抛异常会留下「注册了一半」的注册表——那种半成品比启动失败更难
   排查，因为它不报错，只是行为诡异。
2. **不自动扫描目录**。装配期代码持有 ``AppContext`` 全权，发现来源必须显式声明。
3. **装配在进程内，工具执行可走沙箱**。ADR-003 说的 Docker 短命容器指的是执行期。
4. **不做热卸载**。卸干净需要「谁在用」的登记表，没有就必须不做。

依赖纪律：kernel 不 import agentkit，所以这里对工具做**结构性判定**
（要有 ``id`` / ``name``），而不是 ``isinstance(item, ToolSpec)``。真正的类型约束
由插件自己从 agentkit 导入的类型保证，加载器只守「命名空间属于自己」这一条。
"""

from __future__ import annotations

import importlib
import time
from dataclasses import dataclass
from enum import StrEnum
from importlib.metadata import entry_points
from typing import Any, Iterable, Protocol

from .abi import check_compat
from .context import AppContext, flatten_tool_name, split_tool_id
from .module import ModuleManifest

__all__ = (
    "LoadedPlugin",
    "PluginLoadError",
    "PluginLoader",
    "PluginReport",
    "PluginStage",
)


class PluginLoadError(Exception):
    """加载器**用错了**（参数非法、快照格式不对）。

    插件被拒载**不抛**这个异常——那是一个可预期结果，用 ``PluginReport.ok=False``
    表达。宿主通常想批量装、跳过坏的；把"插件不合格"做成异常会让调用方被迫写一堆
    try/except，最后往往是整批放弃。
    """


class PluginStage(StrEnum):
    """卡在哪一步。没有它，运维只知道"加载失败"，不知道该改 abi 还是改代码。"""

    IMPORT = "import"
    CONTRACT = "contract"
    MANIFEST = "manifest"
    ABI = "abi"
    DUPLICATE = "duplicate"
    NAMESPACE = "namespace"
    DEPENDENCY = "dependency"
    REGISTER = "register"
    VERIFY = "verify"


@dataclass(frozen=True)
class PluginReport:
    """一次加载的结果。成功与失败共用一个形状，便于列表展示。"""

    ok: bool
    package: str
    module_id: str = ""
    tools: tuple[str, ...] = ()
    duration_ms: float = 0.0
    stage: PluginStage | None = None
    reason: str = ""
    remedy: str = ""


@dataclass(frozen=True)
class LoadedPlugin:
    """已装上的插件。``manifest`` 保留原对象，宿主可能还要读 provides / nodes。"""

    package: str
    module_id: str
    tools: tuple[str, ...]
    manifest: ModuleManifest


class _SupportsAssembly(Protocol):
    """加载器只需要 ``app.ctx``。不 import ``App`` 是为了避开 kernel 内部循环依赖。"""

    ctx: AppContext


class PluginLoader:
    """插件加载器。一个 app 一份，不持有跨 app 状态。

    :param app: ``create_app()`` 得到的 app（只需要它的 ``ctx``）。
    """

    __slots__ = ("_app", "_loaded")

    def __init__(self, app: _SupportsAssembly) -> None:
        ctx = getattr(app, "ctx", None)
        if not isinstance(ctx, AppContext):
            raise PluginLoadError(
                "PluginLoader 需要一个带 ctx: AppContext 的 app（用 create_app() 得到），"
                f"当前拿到的是 {type(app).__name__}"
            )
        self._app = app
        self._loaded: dict[str, LoadedPlugin] = {}

    @property
    def loaded(self) -> tuple[LoadedPlugin, ...]:
        """已装上的插件（按加载顺序）。"""
        return tuple(self._loaded.values())

    @property
    def loaded_ids(self) -> tuple[str, ...]:
        return tuple(self._loaded)

    # ------------------------------------------------------------------ 加载
    def load(self, package: str) -> PluginReport:
        """加载一个插件包。**不抛插件异常**，一切结论都在返回值里。"""
        started = time.perf_counter()
        name = package.strip() if isinstance(package, str) else ""
        if not name:
            raise PluginLoadError("package 必须是非空字符串")

        def elapsed() -> float:
            return round((time.perf_counter() - started) * 1000, 2)

        def fail(
            stage: PluginStage,
            reason: str,
            remedy: str = "",
            module_id: str = "",
        ) -> PluginReport:
            return PluginReport(
                ok=False,
                package=name,
                module_id=module_id,
                duration_ms=elapsed(),
                stage=stage,
                reason=reason,
                remedy=remedy,
            )

        ctx = self._app.ctx

        # 1. import
        try:
            module = importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001 - 插件导入可能抛任何东西
            return fail(
                PluginStage.IMPORT,
                f"{type(exc).__name__}: {exc}",
                "确认包已安装、包名拼写正确；缺第三方依赖时先由宿主决定是否安装",
            )

        # 2. 契约三件
        manifest = getattr(module, "MANIFEST", None)
        tools = getattr(module, "TOOLS", None)
        register = getattr(module, "register", None)
        missing = [
            attr
            for attr, value in (("MANIFEST", manifest), ("TOOLS", tools), ("register", register))
            if value is None
        ]
        if missing:
            return fail(
                PluginStage.CONTRACT,
                f"插件缺少 {', '.join(missing)}",
                "用 `apex plugin new <name>` 生成骨架再改：契约是 MANIFEST / TOOLS / register",
            )
        if not callable(register):
            return fail(PluginStage.CONTRACT, "register 必须可调用")
        if not isinstance(tools, (tuple, list)):
            return fail(
                PluginStage.CONTRACT,
                f"TOOLS 必须是 tuple 或 list，当前 {type(tools).__name__}",
            )

        # 3. manifest 必须是真类型，不接受 duck typing 冒充
        if not isinstance(manifest, ModuleManifest):
            return fail(
                PluginStage.MANIFEST,
                f"MANIFEST 必须是 ModuleManifest，当前 {type(manifest).__name__}",
                "从 apexpilot.kernel 导入 ModuleManifest，不要自己拼一个同名对象",
            )

        # 4. ABI 兼容（check_compat 只做判定，不改状态——这正是我们要的时序）
        compat = check_compat(manifest.abi)
        if not compat.ok:
            # 用 message 而不是 reason：message 是四要素完整文本（插件要求 / 宿主 /
            # 原因 / 修复）。这里只取 reason 的话，「谁声明的 ABI」那半句就丢了——
            # 而装载报错正是用户唯一能看到它的地方。remedy 仍单独给，界面要拿它做建议。
            return fail(PluginStage.ABI, compat.message, compat.remedy, manifest.id)

        # 5. 重复登记
        registered_ids = {item.id for item in ctx.modules.all_manifests()}
        if manifest.id in registered_ids:
            return fail(
                PluginStage.DUPLICATE,
                f"模块 {manifest.id!r} 已登记（同名取拒绝，不覆写）",
                "确认是不是重复加载；确实要换实现请显式卸载后再装，或换一个 module id",
                manifest.id,
            )

        # 6. 工具预检：结构 + 命名空间归属 + 与已注册冲突
        for item in tools:
            tool_id = getattr(item, "id", None)
            if not isinstance(tool_id, str) or not tool_id:
                return fail(
                    PluginStage.CONTRACT,
                    f"TOOLS 里有元素没有字符串 id（{type(item).__name__}）",
                    "TOOLS 里放的应是 ToolSpec（用 @tool 装饰得到）",
                    manifest.id,
                )
            try:
                namespace, _ = split_tool_id(tool_id)
            except ValueError as exc:
                return fail(PluginStage.NAMESPACE, str(exc), "", manifest.id)
            # 防冒充：没有这条，插件能注册 module:knowledge.search 这类别人的工具
            expected = f"module:{manifest.id}"
            if namespace != expected:
                return fail(
                    PluginStage.NAMESPACE,
                    f"工具 {tool_id!r} 不属于本模块：命名空间应为 {expected!r}，实际 {namespace!r}",
                    f"把 @tool(id=...) 改成 {expected}.<名称>",
                    manifest.id,
                )
            if ctx.tool_registry.has(tool_id):
                return fail(
                    PluginStage.NAMESPACE,
                    f"工具 {tool_id!r} 已被注册",
                    "换个工具名；同名不覆写",
                    manifest.id,
                )

        # 7. 依赖：必须在调 register 之前判，否则插件可能已登记了一半才发现缺依赖
        missing_deps = [dep for dep in manifest.requires if dep not in registered_ids]
        if missing_deps:
            return fail(
                PluginStage.DEPENDENCY,
                f"缺少依赖模块：{', '.join(missing_deps)}",
                "先加载依赖模块，或从 MANIFEST.requires 里去掉",
                manifest.id,
            )

        # 8. 事务：快照 → register → 校验 → 不对就整批还原
        tools_before = ctx.tool_registry.snapshot()
        modules_before = ctx.modules.snapshot()
        try:
            register(self._app)
        except Exception as exc:  # noqa: BLE001 - 插件代码可能抛任何东西
            self._rollback(tools_before, modules_before)
            return fail(
                PluginStage.REGISTER,
                f"register() 抛错：{type(exc).__name__}: {exc}",
                "已回滚到装配前状态，宿主未被污染；修好插件再试",
                manifest.id,
            )

        problems: list[str] = []
        if manifest.id not in {item.id for item in ctx.modules.all_manifests()}:
            problems.append("MANIFEST 没有登记")
        missing_tools = [
            getattr(item, "id", "?") for item in tools if not ctx.tool_registry.has(item.id)
        ]
        if missing_tools:
            problems.append(f"这些工具没有注册：{', '.join(missing_tools)}")
        if problems:
            self._rollback(tools_before, modules_before)
            return fail(
                PluginStage.VERIFY,
                "；".join(problems),
                "register() 必须同时登记 MANIFEST 与 TOOLS 里的全部工具（通常就是"
                " app.ctx.modules.register(MANIFEST) + register_tools(ctx.tool_registry, TOOLS)）",
                manifest.id,
            )

        flat_names = tuple(
            str(getattr(item, "name", None) or flatten_tool_name(item.id)) for item in tools
        )
        self._loaded[manifest.id] = LoadedPlugin(
            package=name,
            module_id=manifest.id,
            tools=flat_names,
            manifest=manifest,
        )
        return PluginReport(
            ok=True,
            package=name,
            module_id=manifest.id,
            tools=flat_names,
            duration_ms=elapsed(),
        )

    def load_all(self, packages: Iterable[str]) -> tuple[PluginReport, ...]:
        """按给定顺序逐个加载。**一个失败不影响后面的**——批量装的常见场景是
        「装十个，跳过不兼容的那两个」，逐个返回才能让人看到完整结果。"""
        return tuple(self.load(package) for package in packages)

    def load_entry_points(self, group: str = "apexpilot.plugins") -> tuple[PluginReport, ...]:
        """按 entry point 分组加载。**必须被显式调用**，不做启动时自动扫描。

        自动扫描把「装了什么」变成「环境里有什么」：装配期代码持有 ``AppContext``
        全权，等于把宿主交给随机安装的包。另外出问题时也说不清到底加载了哪几个。
        """
        found = entry_points()
        selected = found.select(group=group) if hasattr(found, "select") else found.get(group, ())
        reports: list[PluginReport] = []
        for entry in sorted(selected, key=lambda item: item.name):
            # entry.value 形如 "包名.模块:属性"，加载的是包名部分
            package = str(getattr(entry, "value", "")).split(":", 1)[0].strip()
            if not package:
                continue
            reports.append(self.load(package))
        return tuple(reports)

    # ------------------------------------------------------------------ 内部
    def _rollback(self, tools_before: Any, modules_before: Any) -> None:
        self._app.ctx.tool_registry.restore(tools_before)
        self._app.ctx.modules.restore(modules_before)
