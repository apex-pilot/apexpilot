"""ABI 兼容判定、工具命名空间与显式覆盖、启动前校验的原子性。

这些测试守护的是「冲突必须显式报错、不得静默降级」这条底线：任何一条放宽，
插件生态就会从「装不上」变成「装上了但生效的是谁不可推断」。
"""

from __future__ import annotations

from typing import Any, Callable

import pytest

from apexpilot.kernel import (
    SUPPORTED_ABI,
    ModuleManifest,
    ToolRegistry,
    audit_supported_majors,
    check_compat,
    create_app,
    flatten_tool_name,
    parse_abi,
    split_tool_id,
)
from apexpilot.kernel.errors import AbiIncompatibleError, DuplicateToolError


def _manifest(module_id: str, abi: str = "1.0", **kwargs: Any) -> ModuleManifest:
    return ModuleManifest(id=module_id, version="1.0.0", abi=abi, **kwargs)


# ------------------------------------------------------------------- ABI 解析
def test_parse_abi_accepts_major_minor() -> None:
    assert parse_abi("1.4") == (1, 4)
    assert parse_abi(" 12.0 ") == (12, 0)


@pytest.mark.parametrize("bad", ["1", "1.", ".1", "1.0.0", "", "   ", "v1.0", "1.x", None, 1.0])
def test_parse_abi_rejects_malformed(bad: object) -> None:
    with pytest.raises(ValueError):
        parse_abi(bad)


# ------------------------------------------------------------------- 兼容矩阵
def test_same_major_lower_minor_is_compatible() -> None:
    compat = check_compat("1.0")
    assert compat.ok
    assert not compat.deprecated


def test_same_major_higher_minor_is_rejected() -> None:
    compat = check_compat("1.9", host_abi=(1, 0))
    assert not compat.ok
    assert "次版本" in compat.reason


def test_previous_major_is_allowed_but_deprecated() -> None:
    compat = check_compat("1.0", host_abi=(2, 0), supported_majors=(2, 1))
    assert compat.ok
    assert compat.deprecated


def test_too_old_major_is_rejected() -> None:
    compat = check_compat("1.0", host_abi=(3, 0), supported_majors=(3, 2))
    assert not compat.ok
    assert "超出保留期" in compat.reason


def test_future_major_is_rejected() -> None:
    compat = check_compat("9.0")
    assert not compat.ok
    assert "更高" in compat.reason or "高于" in compat.reason
    assert "宿主还没有的接口" in compat.reason


def test_rejection_message_carries_all_four_parts() -> None:
    """报错必须能直接照着改：插件要求 / 宿主支持 / 原因 / 修复，缺一段就得翻源码。"""
    message = check_compat("9.0").message
    assert "插件要求 9.0" in message
    assert "宿主" in message and "支持 major" in message
    assert "原因" in message
    assert "修复" in message


# --------------------------------------------------------------- 保留期自洽审计
def test_audit_passes_with_current_declarations() -> None:
    assert audit_supported_majors() == []


def test_audit_flags_more_majors_than_allowed() -> None:
    problems = audit_supported_majors(supported_majors=(3, 2, 1), current_abi=(3, 0))
    assert any("超过上限" in p for p in problems)


def test_audit_flags_forgotten_removal() -> None:
    problems = audit_supported_majors(
        supported_majors=(2, 1), removed_when={1: 2}, current_abi=(2, 0)
    )
    assert any("仍在支持列表" in p for p in problems)


def test_audit_flags_early_removal() -> None:
    problems = audit_supported_majors(
        supported_majors=(2,), removed_when={1: 3}, current_abi=(2, 0)
    )
    assert any("提前移除" in p for p in problems)


def test_audit_flags_non_contiguous_majors() -> None:
    problems = audit_supported_majors(supported_majors=(3, 1), current_abi=(3, 0))
    assert any("连续递减" in p for p in problems)


# ------------------------------------------------------------------ 模块清单
def test_manifest_requires_abi() -> None:
    with pytest.raises(TypeError):
        ModuleManifest(id="m", version="1.0.0")  # type: ignore[call-arg]


def test_manifest_rejects_bad_abi() -> None:
    with pytest.raises(ValueError):
        _manifest("m", abi="v1")


def test_manifest_normalizes_overrides_to_tuple() -> None:
    manifest = _manifest("m", overrides=["builtin.web.search"])
    assert manifest.overrides == ("builtin.web.search",)


def test_manifest_rejects_blank_override_target() -> None:
    with pytest.raises(ValueError):
        _manifest("m", overrides=["  "])


# ------------------------------------------------------------------ 工具命名
def test_split_tool_id_accepts_namespaced_ids() -> None:
    assert split_tool_id("builtin.web.search") == ("builtin", "web.search")
    assert split_tool_id("module:knowledge.search") == ("module:knowledge", "search")
    assert split_tool_id("mcp:browser.navigate") == ("mcp:browser", "navigate")


@pytest.mark.parametrize("bad", ["search", "", ".search", "ns.", "ns..name", "ns:type."])
def test_split_tool_id_rejects_unnamespaced(bad: str) -> None:
    with pytest.raises(ValueError):
        split_tool_id(bad)


def test_flatten_tool_name_uses_double_underscore() -> None:
    assert flatten_tool_name("mcp:browser.navigate") == "mcp_browser__navigate"
    assert flatten_tool_name("plugin:acme.crm.lookup") == "plugin_acme__crm__lookup"


def test_register_rejects_missing_namespace() -> None:
    registry = ToolRegistry("app-a")
    with pytest.raises(ValueError):
        registry.register("search", lambda: None)


def test_duplicate_tool_without_override_raises() -> None:
    registry = ToolRegistry("app-a")
    registry.register("builtin.web.search", lambda: "first")
    with pytest.raises(DuplicateToolError) as excinfo:
        registry.register("builtin.web.search", lambda: "second")
    assert "override" in str(excinfo.value)


def test_override_hides_previous_implementation() -> None:
    registry = ToolRegistry("app-a")
    registry.register("builtin.web.search", lambda: "builtin")
    registry.register("plugin:acme.web.search", lambda: "plugin", override=False)

    # 显式覆盖：新实现可见，旧实现降级为隐藏但仍可直接调用
    registry.register("builtin.web.search", lambda: "patched", override=True)
    assert registry.get("builtin.web.search")() == "patched"
    assert registry.hidden("builtin.web.search")() == "builtin"
    assert registry.hidden_names() == ("builtin.web.search",)


def test_unregister_restores_hidden_implementation() -> None:
    """卸载覆盖者应当让原实现回到可见状态，而不是连带删掉内置能力。"""
    registry = ToolRegistry("app-a")
    registry.register("builtin.web.search", lambda: "builtin")
    registry.register("builtin.web.search", lambda: "patched", override=True)

    assert registry.unregister("builtin.web.search") is True
    assert registry.get("builtin.web.search")() == "builtin"
    assert registry.hidden("builtin.web.search") is None


def test_alias_map_is_reversible_via_table() -> None:
    """扁平化规则本身不可逆，反向还原只能靠这张表。"""
    registry = ToolRegistry("app-a")
    registry.register("module:knowledge.search", lambda: None)
    aliases = registry.alias_map()
    assert aliases == {"module_knowledge__search": "module:knowledge.search"}


def test_check_conflicts_detects_collision_after_flattening() -> None:
    """`:`→`_` 与名称里本来的下划线无法区分，两个不同 id 会压成同一个函数名。"""
    registry = ToolRegistry("app-a")
    registry.register("module:knowledge.search", lambda: None)
    registry.register("module_knowledge.search", lambda: None)
    problems = registry.check_conflicts()
    assert len(problems) == 1
    assert "module_knowledge__search" in problems[0]


def test_check_conflicts_is_clean_for_distinct_names() -> None:
    registry = ToolRegistry("app-a")
    registry.register("builtin.web.search", lambda: None)
    registry.register("module:knowledge.search", lambda: None)
    assert registry.check_conflicts() == []


# ------------------------------------------------------------ 启动前校验原子性
def _app(make_settings: Callable[..., Any]) -> Any:
    return create_app(make_settings())


def test_startup_rejects_incompatible_module_and_stays_unstarted(
    make_settings: Callable[..., Any],
) -> None:
    app = _app(make_settings)
    app.ctx.modules.register(_manifest("future.module", abi="9.0"))

    with pytest.raises(AbiIncompatibleError) as excinfo:
        app.startup()
    assert not app.is_started
    assert "future.module" in str(excinfo.value)
    assert "修复" in str(excinfo.value)


def test_startup_accepts_module_on_current_abi(make_settings: Callable[..., Any]) -> None:
    app = _app(make_settings)
    app.ctx.modules.register(_manifest("ok.module", abi=f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}"))
    app.startup()
    assert app.is_started
    app.shutdown()


def test_startup_rejects_tool_flat_name_collision(make_settings: Callable[..., Any]) -> None:
    app = _app(make_settings)
    app.ctx.tool_registry.register("module:knowledge.search", lambda: None)
    app.ctx.tool_registry.register("module_knowledge.search", lambda: None)

    with pytest.raises(DuplicateToolError):
        app.startup()
    assert not app.is_started


def test_startup_rejects_override_of_missing_tool(make_settings: Callable[..., Any]) -> None:
    app = _app(make_settings)
    app.ctx.modules.register(_manifest("m", overrides=("builtin.web.search",)))

    with pytest.raises(DuplicateToolError) as excinfo:
        app.startup()
    assert "不存在" in str(excinfo.value)
    assert not app.is_started


def test_startup_rejects_settings_abi_mismatch(make_settings: Callable[..., Any]) -> None:
    """配置不能把宿主“声称”成它没实现的 ABI。"""
    app = create_app(make_settings(abi_version="2.0"))
    with pytest.raises(AbiIncompatibleError) as excinfo:
        app.startup()
    assert "不一致" in str(excinfo.value)
    assert not app.is_started


def test_startup_accepts_settings_abi_matching_constant(make_settings: Callable[..., Any]) -> None:
    declared = f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}"
    app = create_app(make_settings(abi_version=declared))
    app.startup()
    assert app.is_started
    app.shutdown()
