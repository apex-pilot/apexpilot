"""插件契约的具体判定项。

每条都必须是「能自动化判定的事实」，且**判据写在报错里** —— 插件作者不该为了知道
自己哪里不合规而去读框架源码。

检查顺序按「从外到内」排：先确认包能导入，再看 manifest，再看装配，最后看工具细节。
前一步失败会让后一步没有意义，所以遇到致命项就提前收工，避免一次抛出十几条连锁错误。
"""

from __future__ import annotations

from typing import Any

from ..agentkit import ToolSpec
from ..kernel import (
    SUPPORTED_ABI,
    ModuleManifest,
    Settings,
    check_compat,
    create_app,
    split_tool_id,
)
from .loader import LoadedPlugin
from .report import FAIL, OK, WARN, Check

__all__ = ("collect",)

#: 给模型的工具描述只允许这三个键 —— 多塞字段会让部分供应商直接报错。
SCHEMA_KEYS = {"name", "description", "parameters"}


def _check_manifest(plugin: LoadedPlugin) -> tuple[Check, ModuleManifest | None]:
    manifest = getattr(plugin.module, "MANIFEST", None)
    if not isinstance(manifest, ModuleManifest):
        return (
            Check(
                "模块清单",
                FAIL,
                "没有导出 MANIFEST，或它不是 ModuleManifest 实例"
                "（约定：包内 __init__.py 导出 MANIFEST）",
            ),
            None,
        )
    return (
        Check(
            "模块清单",
            OK,
            f"id={manifest.id} version={manifest.version} abi={manifest.abi}",
        ),
        manifest,
    )


def _check_id(plugin: LoadedPlugin, manifest: ModuleManifest) -> Check:
    if manifest.id == plugin.package:
        return Check("模块标识", OK, manifest.id)
    return Check(
        "模块标识",
        FAIL,
        f"MANIFEST.id={manifest.id!r} 与包名 {plugin.package!r} 不一致 ——"
        "宿主日志里只能看到 id，两者不同会让「这个模块是哪来的」无从追",
    )


def _check_abi(manifest: ModuleManifest) -> Check:
    compat = check_compat(manifest.abi)
    if not compat.ok:
        return Check("ABI 兼容", FAIL, compat.message)
    if compat.deprecated:
        return Check("ABI 兼容", WARN, compat.message)
    host = f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}"
    return Check("ABI 兼容", OK, f"abi {manifest.abi} 与宿主 {host} 兼容")


def _check_register(plugin: LoadedPlugin) -> tuple[Check, Any]:
    register = getattr(plugin.module, "register", None)
    if not callable(register):
        return (
            Check("装配入口", FAIL, "没有可调用的 register(app)（约定：包内导出 register）"),
            None,
        )
    return Check("装配入口", OK, "register(app) 可调用"), register


def _check_assembly(register: Any, manifest: ModuleManifest) -> tuple[list[Check], Any]:
    """在干净 app 上真装配一次。返回检查项与 app（失败时 app 为 None）。"""
    app = create_app(Settings(app_name="contract-host", env="test"))
    try:
        register(app)
    except Exception as error:  # noqa: BLE001 - 插件代码抛什么都得原样报出来
        return (
            [
                Check(
                    "装配成功",
                    FAIL,
                    f"register(app) 抛异常：{type(error).__name__}: {error}",
                )
            ],
            None,
        )

    checks = [Check("装配成功", OK, "在干净 app 上装配无异常")]

    registered = [item.id for item in app.ctx.modules.all_manifests()]
    if manifest.id in registered:
        checks.append(Check("登记模块", OK, f"已登记：{', '.join(registered)}"))
    else:
        checks.append(
            Check(
                "登记模块",
                FAIL,
                f"register 后模块清单里没有 {manifest.id}（实际：{registered or '空'}）——"
                "约定是 register 里调用 app.ctx.modules.register(MANIFEST)",
            )
        )

    try:
        app.startup()
    except Exception as error:  # noqa: BLE001
        # 只取第一行：完整诊断（原因 + 修复）通常已在「ABI 兼容」那条里说过，
        # 这里重复整段只会让人以为出了两个不同的问题
        headline = str(error).splitlines()[0]
        checks.append(
            Check("启动期校验", FAIL, f"startup 失败：{type(error).__name__}: {headline}")
        )
    else:
        checks.append(Check("启动期校验", OK, "startup 通过（含 ABI 与覆盖声明校验）"))
    return checks, app


def _check_tools(plugin: LoadedPlugin, manifest: ModuleManifest, app: Any) -> list[Check]:
    checks: list[Check] = []
    names = tuple(app.ctx.tool_registry.names())
    checks.append(
        Check(
            "注册工具",
            OK if names else WARN,
            f"{len(names)} 个：{', '.join(names)}"
            if names
            else "没有注册工具（若本模块只提供路由或事件，可忽略）",
        )
    )
    if not names:
        return checks

    bad: list[str] = []
    expected_prefix = f"module:{manifest.id}."
    for name in names:
        try:
            split_tool_id(name)
        except ValueError as error:
            bad.append(f"{name}（{error}）")
            continue
        if not name.startswith(expected_prefix):
            bad.append(f"{name}（应以 {expected_prefix} 开头）")
    checks.append(
        Check(
            "工具命名",
            FAIL if bad else OK,
            "；".join(bad) if bad else f"全部使用 {expected_prefix}* 前缀",
        )
    )

    specs = tuple(getattr(plugin.module, "TOOLS", ()) or ())
    if not specs:
        checks.append(
            Check(
                "工具描述",
                WARN,
                "没有导出 TOOLS，无法校验给模型的工具描述"
                "（约定：TOOLS 为 ToolSpec 元组，同时用于自检）",
            )
        )
        return checks

    problems: list[str] = []
    for spec in specs:
        if not isinstance(spec, ToolSpec):
            problems.append(f"{spec!r} 不是 ToolSpec")
            continue
        schema = spec.schema()
        if set(schema) != SCHEMA_KEYS:
            problems.append(
                f"{spec.id}：schema 键应为 {sorted(SCHEMA_KEYS)}，实际 {sorted(schema)}"
            )
            continue
        if not str(schema.get("description") or "").strip():
            problems.append(f"{spec.id}：description 为空，模型不知道这个工具做什么")
        parameters = schema.get("parameters") or {}
        if parameters.get("additionalProperties") is not False:
            problems.append(
                f"{spec.id}：parameters.additionalProperties 必须为 false，"
                "否则模型可以塞任意字段绕过校验"
            )
    checks.append(
        Check(
            "工具描述",
            FAIL if problems else OK,
            "；".join(problems) if problems else f"{len(specs)} 个工具描述合法",
        )
    )
    return checks


def _check_packaging(plugin: LoadedPlugin, manifest: ModuleManifest) -> list[Check]:
    checks: list[Check] = []
    readme = plugin.path / "README.md"
    checks.append(
        Check(
            "README",
            OK if readme.exists() else WARN,
            str(readme.relative_to(plugin.path))
            if readme.exists()
            else "缺 README.md：集成方会不知道这个插件干什么",
        )
    )
    if manifest.enabled_by_default:
        checks.append(
            Check(
                "默认启用",
                WARN,
                "enabled_by_default=True：装进宿主就立即生效，确认这是有意的",
            )
        )
    return checks


def collect(plugin: LoadedPlugin) -> list[Check]:
    """按顺序跑完全部检查。致命项失败时提前收工。"""
    checks: list[Check] = [
        Check("包可导入", OK, f"{plugin.package}（{plugin.path}）"),
    ]

    manifest_check, manifest = _check_manifest(plugin)
    checks.append(manifest_check)
    if manifest is None:
        return checks

    checks.append(_check_id(plugin, manifest))
    checks.append(_check_abi(manifest))

    register_check, register = _check_register(plugin)
    checks.append(register_check)
    if register is None:
        return checks

    assembly_checks, app = _check_assembly(register, manifest)
    checks.extend(assembly_checks)
    if app is None:
        return checks

    checks.extend(_check_tools(plugin, manifest, app))
    checks.extend(_check_packaging(plugin, manifest))
    app.shutdown()
    return checks
