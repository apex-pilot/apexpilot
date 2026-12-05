"""模块清单与依赖闭包：拓扑序、缺依赖、循环依赖、重复注册、关闭可选模块。"""

from __future__ import annotations

import pytest

from apexpilot.kernel import ModuleManifest, ModuleRegistry
from apexpilot.kernel.errors import (
    CircularDependencyError,
    DuplicateModuleError,
    MissingDependencyError,
    UnknownModuleError,
)


def _manifest(module_id: str, *requires: str, enabled: bool = True) -> ModuleManifest:
    return ModuleManifest(
        id=module_id,
        version="1.0.0",
        abi="1.0",
        requires=tuple(requires),
        enabled_by_default=enabled,
    )


def _registry(*manifests: ModuleManifest) -> ModuleRegistry:
    registry = ModuleRegistry()
    for manifest in manifests:
        registry.register(manifest)
    return registry


# ----------------------------------------------------------------------- 拓扑序
def test_topological_order_puts_dependencies_first() -> None:
    registry = _registry(
        _manifest("app.core"),
        _manifest("app.knowledge", "app.storage", "app.core"),
        _manifest("app.storage", "app.core"),
    )

    resolved = [manifest.id for manifest in registry.resolve(["app.knowledge"])]

    assert resolved.index("app.core") < resolved.index("app.storage")
    assert resolved.index("app.storage") < resolved.index("app.knowledge")
    assert resolved == ["app.core", "app.storage", "app.knowledge"]


def test_enabled_list_order_does_not_break_topology() -> None:
    registry = _registry(
        _manifest("base"),
        _manifest("middle", "base"),
        _manifest("top", "middle"),
    )

    resolved = [manifest.id for manifest in registry.resolve(["top", "middle", "base"])]

    assert resolved == ["base", "middle", "top"]


# ------------------------------------------------------------------------ 缺依赖
def test_missing_dependency_message_names_both_sides() -> None:
    registry = _registry(_manifest("app.knowledge", "app.graph"), _manifest("app.cache", "redis"))

    with pytest.raises(MissingDependencyError) as excinfo:
        registry.resolve(["app.knowledge", "app.cache"])

    message = str(excinfo.value)
    assert "app.graph" in message
    assert "app.knowledge" in message
    assert "redis" in message
    assert "app.cache" in message


def test_missing_dependencies_lists_every_problem() -> None:
    registry = _registry(_manifest("app.knowledge", "app.graph"), _manifest("app.cache", "redis"))

    missing = registry.missing_dependencies(["app.knowledge", "app.cache"])

    assert missing == {"app.cache": ("redis",), "app.knowledge": ("app.graph",)}


# ---------------------------------------------------------------------- 循环依赖
def test_circular_dependency_message_shows_full_cycle() -> None:
    registry = _registry(
        _manifest("mod.a", "mod.b"),
        _manifest("mod.b", "mod.c"),
        _manifest("mod.c", "mod.a"),
    )

    with pytest.raises(CircularDependencyError) as excinfo:
        registry.resolve(["mod.a"])

    message = str(excinfo.value)
    assert "mod.a → mod.b → mod.c → mod.a" in message


def test_self_dependency_is_rejected_at_manifest_level() -> None:
    with pytest.raises(ValueError):
        _manifest("mod.a", "mod.a")


# ---------------------------------------------------------------------- 重复注册
def test_duplicate_registration_is_rejected() -> None:
    registry = _registry(_manifest("mod.a"))

    with pytest.raises(DuplicateModuleError):
        registry.register(_manifest("mod.a"))


def test_unknown_module_is_rejected() -> None:
    registry = _registry(_manifest("mod.a"))

    with pytest.raises(UnknownModuleError):
        registry.get("mod.nope")
    with pytest.raises(UnknownModuleError):
        registry.resolve(["mod.nope"])


# ------------------------------------------------------------------ 关闭可选模块
def test_disabled_module_dependencies_are_not_validated() -> None:
    # app.optional 依赖一个没登记的模块，但它默认不启用：启用 app.core 时不该受影响
    registry = _registry(
        _manifest("app.core"),
        _manifest("app.optional", "app.missing", enabled=False),
    )

    resolved = [manifest.id for manifest in registry.resolve(["app.core"])]

    assert resolved == ["app.core"]
    assert registry.missing_dependencies(["app.core"]) == {}


def test_enabling_optional_module_surfaces_its_missing_dependency() -> None:
    registry = _registry(
        _manifest("app.core"),
        _manifest("app.optional", "app.missing", enabled=False),
    )

    with pytest.raises(MissingDependencyError) as excinfo:
        registry.resolve(["app.core", "app.optional"])

    assert "app.missing" in str(excinfo.value)


# ------------------------------------------------------------------------ 其他
def test_all_manifests_keeps_registration_order() -> None:
    registry = _registry(_manifest("mod.a"), _manifest("mod.b"))

    assert [manifest.id for manifest in registry.all_manifests()] == ["mod.a", "mod.b"]


def test_registries_are_independent() -> None:
    first = _registry(_manifest("mod.a"))
    second = ModuleRegistry()

    assert [manifest.id for manifest in first.all_manifests()] == ["mod.a"]
    assert second.all_manifests() == ()
    # 同名模块在另一个注册表里可以独立登记
    second.register(_manifest("mod.a"))
    assert second.get("mod.a").id == "mod.a"


# ------------------------------------------------------------ Q-09 节点声明
def test_manifest_nodes_default_to_empty() -> None:
    """不声明节点是合法的——纯配置型模块没有节点。"""
    assert _manifest("mod.a").nodes == ()


def test_node_decl_accepts_explicit_versions() -> None:
    from apexpilot.kernel import NodeDecl

    decl = NodeDecl(type="order_lookup", versions=[1, 2])  # type: ignore[arg-type]

    assert decl.versions == (1, 2)


@pytest.mark.parametrize(
    ("versions", "reason"),
    [
        ((), "空列表等于不声明"),
        ((1, 1), "重复"),
        ((0,), "非正整数"),
        ((-1,), "负数"),
        ((True,), "bool 不是合法版本"),
    ],
)
def test_node_decl_rejects_bad_versions(versions: tuple, reason: str) -> None:
    from apexpilot.kernel import NodeDecl

    with pytest.raises(ValueError):
        NodeDecl(type="x", versions=versions)


def test_manifest_rejects_duplicate_node_types() -> None:
    from apexpilot.kernel import NodeDecl

    with pytest.raises(ValueError, match="重复声明节点类型"):
        ModuleManifest(
            id="mod.dup",
            version="1.0.0",
            abi="1.0",
            nodes=(NodeDecl(type="x", versions=(1,)), NodeDecl(type="x", versions=(2,))),
        )


def test_manifest_rejects_non_node_decl() -> None:

    with pytest.raises(TypeError, match="只能包含 NodeDecl"):
        ModuleManifest(
            id="mod.bad",
            version="1.0.0",
            abi="1.0",
            nodes=("x",),  # type: ignore[arg-type]
        )
