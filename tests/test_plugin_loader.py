"""插件加载器：预检顺序、事务式装配、回滚，以及「不自动扫描」的发现口径。

重点是那些**留下半成品**的场景——它们比启动失败更难排查，因为不报错，
只是行为诡异（工具在、manifest 不在；或反过来）。
"""

from __future__ import annotations

from typing import Any

import pytest

from apexpilot.kernel import (
    PluginLoader,
    PluginLoadError,
    PluginStage,
    Settings,
    ToolRegistry,
    create_app,
)

GOOD = "plugin_fixtures.good"
GOOD2 = "plugin_fixtures.good2"
BOOM = "plugin_fixtures.boom"
NO_MANIFEST = "plugin_fixtures.no_manifest"
FORGET_TOOLS = "plugin_fixtures.forget_tools"


def _app() -> Any:
    return create_app(Settings(app_name="plugin-test").validate())


def _module_ids(app: Any) -> set[str]:
    return {item.id for item in app.ctx.modules.all_manifests()}


# ------------------------------------------------------------------ 正常路径
def test_loads_good_plugin() -> None:
    app = _app()
    report = PluginLoader(app).load(GOOD)
    assert report.ok, report.reason
    assert report.module_id == "fixture_good"
    assert report.tools == ("module_fixture_good__echo",)
    assert "fixture_good" in _module_ids(app)
    assert app.ctx.tool_registry.has("module:fixture_good.echo")
    assert report.duration_ms >= 0


def test_two_plugins_are_independent() -> None:
    app = _app()
    loader = PluginLoader(app)
    assert loader.load(GOOD).ok
    assert loader.load(GOOD2).ok
    assert loader.loaded_ids == ("fixture_good", "fixture_second")
    assert app.ctx.tool_registry.has("module:fixture_good.echo")
    assert app.ctx.tool_registry.has("module:fixture_second.now")


# ------------------------------------------------------------------ 预检各阶段
def test_import_failure_reports_package() -> None:
    report = PluginLoader(_app()).load("definitely_not_a_real_module_xyz")
    assert not report.ok
    assert report.stage is PluginStage.IMPORT
    assert "definitely_not_a_real_module_xyz" in report.package
    assert report.remedy


def test_missing_register() -> None:
    report = PluginLoader(_app()).load("plugin_fixtures.no_register")
    assert not report.ok
    assert report.stage is PluginStage.CONTRACT
    assert "register" in report.reason


def test_fake_manifest_is_rejected() -> None:
    """dict 冒充 ModuleManifest 要被拦住，不能被 duck typing 骗过。"""
    report = PluginLoader(_app()).load("plugin_fixtures.fake_manifest")
    assert not report.ok
    assert report.stage is PluginStage.MANIFEST
    assert "ModuleManifest" in report.reason


def test_abi_incompatible() -> None:
    report = PluginLoader(_app()).load("plugin_fixtures.bad_abi")
    assert not report.ok
    assert report.stage is PluginStage.ABI
    assert "99" in report.reason
    assert report.remedy


def test_duplicate_module_id() -> None:
    app = _app()
    loader = PluginLoader(app)
    assert loader.load(GOOD).ok
    second = loader.load(GOOD)
    assert not second.ok
    assert second.stage is PluginStage.DUPLICATE


def test_wrong_namespace_is_rejected() -> None:
    """插件占别人的命名空间等于冒充：既可能覆盖别人，也让排障时溯源错乱。"""
    app = _app()
    report = PluginLoader(app).load("plugin_fixtures.wrong_ns")
    assert not report.ok
    assert report.stage is PluginStage.NAMESPACE
    assert "module:someone_else" in report.reason
    assert not app.ctx.tool_registry.has("module:someone_else.search")


def test_missing_dependency() -> None:
    report = PluginLoader(_app()).load("plugin_fixtures.needs_dep")
    assert not report.ok
    assert report.stage is PluginStage.DEPENDENCY
    assert "module_that_does_not_exist" in report.reason


# ------------------------------------------------------------ 装配失败要回滚
def test_register_exception_rolls_back() -> None:
    """register 注册了工具后崩——工具与 manifest 都必须退回去。"""
    app = _app()
    report = PluginLoader(app).load(BOOM)
    assert not report.ok
    assert report.stage is PluginStage.REGISTER
    assert "RuntimeError" in report.reason
    assert not app.ctx.tool_registry.has("module:fixture_boom.first")
    assert "fixture_boom" not in _module_ids(app)


def test_no_manifest_registered_rolls_back() -> None:
    """工具进去了但 manifest 没登记：工具也要退回。"""
    app = _app()
    report = PluginLoader(app).load(NO_MANIFEST)
    assert not report.ok
    assert report.stage is PluginStage.VERIFY
    assert "MANIFEST" in report.reason
    assert not app.ctx.tool_registry.has("module:fixture_no_manifest.tool")


def test_forget_tools_rolls_back() -> None:
    """manifest 登记了但工具没注册：manifest 也要退回。"""
    app = _app()
    report = PluginLoader(app).load(FORGET_TOOLS)
    assert not report.ok
    assert report.stage is PluginStage.VERIFY
    assert "没有注册" in report.reason
    assert "fixture_forget_tools" not in _module_ids(app)


def test_can_reload_after_rollback() -> None:
    """回滚干净才能重装同一个插件——这是快照恢复是否真的完整的最好证据。"""
    app = _app()
    loader = PluginLoader(app)
    assert not loader.load(BOOM).ok
    assert loader.load(GOOD).ok
    assert app.ctx.tool_registry.has("module:fixture_good.echo")


def test_rolled_back_plugin_does_not_leave_hidden_tools() -> None:
    """插件若覆盖了内置工具再失败，被覆盖的旧实现必须回来。"""
    app = _app()
    app.ctx.tool_registry.register("module:fixture_good.echo", lambda **_: "内置")
    snapshot = app.ctx.tool_registry.snapshot()
    app.ctx.tool_registry.register(
        "module:fixture_good.echo", lambda **_: "插件", override=True
    )
    assert app.ctx.tool_registry.hidden("module:fixture_good.echo") is not None

    app.ctx.tool_registry.restore(snapshot)
    assert app.ctx.tool_registry.hidden("module:fixture_good.echo") is None
    assert app.ctx.tool_registry.get("module:fixture_good.echo")() == "内置"


# ------------------------------------------------------------------ 发现口径
def test_entry_points_are_explicit_only() -> None:
    """不调用就不扫：注册表里没有任何插件是“被测出来的”。"""
    app = _app()
    loader = PluginLoader(app)
    assert loader.loaded == ()
    reports = loader.load_entry_points("apexpilot.nonexistent.group")
    assert reports == ()
    assert loader.loaded == ()


def test_loader_requires_a_real_app() -> None:
    with pytest.raises(PluginLoadError, match="AppContext"):
        PluginLoader(object())  # type: ignore[arg-type]


def test_empty_package_is_a_caller_error() -> None:
    with pytest.raises(PluginLoadError, match="package"):
        PluginLoader(_app()).load("   ")


# --------------------------------------------------------------- registry 契约
def test_tool_registry_snapshot_rejects_garbage() -> None:
    with pytest.raises(ValueError, match="快照格式"):
        ToolRegistry("x").restore({"tools": []})  # type: ignore[arg-type]
