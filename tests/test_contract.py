"""插件契约检查：第三方交给我们之前自己跑的那套判定。

测试重点不只是「合法插件能过」，更是「**不合规时能说清哪里不合规**」——
跑这个命令的人不是框架作者，报错里没有可操作信息，这条检查就等于不存在。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from apexpilot.contract import FAIL, OK, WARN, collect, load_plugin, run

MANIFEST_TMPL = """from apexpilot.kernel import ModuleManifest

MANIFEST = ModuleManifest(
    id="__ID__",
    version="0.1.0",
    abi="__ABI__",
    enabled_by_default=__ENABLED__,
)
"""

ENTRY_TMPL = '''from typing import Any

from apexpilot.agentkit import register_tools, tool
from apexpilot.kernel import App

from .manifest import MANIFEST


@tool(id="__TOOL_ID__")
def echo(text: str) -> dict[str, Any]:
    """原样回显。"""
    return {"echo": text}


TOOLS = (echo,)


def register(app: App) -> None:
    app.ctx.modules.register(MANIFEST)
    register_tools(app.ctx.tool_registry, TOOLS)
'''

INIT_TMPL = """from .manifest import MANIFEST
from .plugin import TOOLS, register

__all__ = ("MANIFEST", "TOOLS", "register")
"""


def build_plugin(
    root: Path,
    *,
    name: str = "demo_plugin",
    abi: str = "1.0",
    manifest_id: str | None = None,
    tool_id: str | None = None,
    enabled: bool = False,
    readme: bool = True,
    init: bool = True,
) -> Path:
    """造一个插件目录，默认是「完全合规」的版本，按参数逐处破坏。"""
    package = root / name
    package.mkdir(parents=True, exist_ok=True)
    if init:
        (package / "__init__.py").write_text(INIT_TMPL, encoding="utf-8")
    (package / "manifest.py").write_text(
        MANIFEST_TMPL.replace("__ID__", manifest_id or name)
        .replace("__ABI__", abi)
        .replace("__ENABLED__", str(enabled)),
        encoding="utf-8",
    )
    (package / "plugin.py").write_text(
        ENTRY_TMPL.replace("__TOOL_ID__", tool_id or f"module:{name}.echo"),
        encoding="utf-8",
    )
    if readme:
        (package / "README.md").write_text("# demo\n", encoding="utf-8")
    return package


def checks_of(path: Path) -> dict[str, str]:
    """跑一遍检查，返回 {检查名: 状态}，便于精确断言某一条。"""
    return {item.name: item.status for item in collect(load_plugin(path))}


def details_of(path: Path) -> dict[str, str]:
    return {item.name: item.detail for item in collect(load_plugin(path))}


# ---------------------------------------------------------------- 合规路径


def test_generated_scaffold_passes_without_warning(tmp_path: Path) -> None:
    """G-SDK-4：脚手架生成的插件必须全绿 —— 连警告都不该有。

    有警告就说明脚手架生成的东西不符合我们自己定的契约，那是脚手架的 bug，
    不能靠「警告不影响加载」糊过去。
    """
    from apexpilot.cli.scaffold import new_plugin

    assert new_plugin("user_profile", directory=str(tmp_path)) == 0
    statuses = checks_of(tmp_path / "user_profile")

    assert statuses, "至少要有几项检查"
    assert FAIL not in statuses.values(), statuses
    assert WARN not in statuses.values(), statuses


def test_run_returns_zero_and_renders_all_checks(tmp_path: Path) -> None:
    lines: list[str] = []
    package = build_plugin(tmp_path)

    code = run(package, lines.append)

    assert code == 0
    text = "\n".join(lines)
    assert "项检查" in text
    assert "0 项失败" in text


def test_json_output_is_parseable(tmp_path: Path) -> None:
    lines: list[str] = []
    code = run(build_plugin(tmp_path), lines.append, as_json=True)

    payload = json.loads("\n".join(lines))
    assert code == 0
    assert payload["summary"][FAIL] == 0
    assert any(item["name"] == "工具命名" for item in payload["checks"])


# ---------------------------------------------------------------- 加载失败


def test_missing_path_reports_instead_of_crashing(tmp_path: Path) -> None:
    lines: list[str] = []
    code = run(tmp_path / "nope", lines.append)

    assert code == 1
    assert "路径不存在" in "\n".join(lines)


def test_non_package_directory_reports_missing_init(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "module.py").write_text("x = 1\n", encoding="utf-8")

    lines: list[str] = []
    assert run(plain, lines.append) == 1
    assert "__init__.py" in "\n".join(lines)


def test_import_error_surfaces_original_exception(tmp_path: Path) -> None:
    package = build_plugin(tmp_path)
    (package / "__init__.py").write_text("raise RuntimeError('我炸了')\n", encoding="utf-8")

    lines: list[str] = []
    assert run(package, lines.append) == 1
    text = "\n".join(lines)
    assert "我炸了" in text
    # 报错要给出下一步动作，而不是只丢一个 traceback
    assert "python -c" in text


# ---------------------------------------------------------------- 契约违例


def test_missing_manifest_is_reported(tmp_path: Path) -> None:
    package = build_plugin(tmp_path)
    (package / "__init__.py").write_text("from .plugin import TOOLS, register\n", encoding="utf-8")

    statuses = checks_of(package)
    assert statuses["模块清单"] == FAIL


def test_manifest_id_must_match_package_name(tmp_path: Path) -> None:
    package = build_plugin(tmp_path, name="demo_plugin", manifest_id="another_name")

    statuses = checks_of(package)
    assert statuses["模块标识"] == FAIL


def test_incompatible_abi_is_rejected(tmp_path: Path) -> None:
    package = build_plugin(tmp_path, abi="99.0")

    statuses = checks_of(package)
    assert statuses["ABI 兼容"] == FAIL


def test_missing_register_is_reported(tmp_path: Path) -> None:
    package = build_plugin(tmp_path)
    (package / "__init__.py").write_text("from .manifest import MANIFEST\n", encoding="utf-8")

    statuses = checks_of(package)
    assert statuses["装配入口"] == FAIL


def test_register_that_does_not_register_manifest_is_caught(tmp_path: Path) -> None:
    package = build_plugin(tmp_path)
    (package / "plugin.py").write_text(
        "from apexpilot.agentkit import register_tools, tool\n"
        "from typing import Any\n\n"
        "@tool(id='module:demo_plugin.echo')\n"
        "def echo(text: str) -> dict[str, Any]:\n"
        '    """回显。"""\n'
        '    return {"echo": text}\n\n'
        "TOOLS = (echo,)\n\n"
        "def register(app):\n"
        "    register_tools(app.ctx.tool_registry, TOOLS)\n",
        encoding="utf-8",
    )

    statuses = checks_of(package)
    assert statuses["装配成功"] == OK
    assert statuses["登记模块"] == FAIL


def test_tool_id_outside_module_namespace_is_caught(tmp_path: Path) -> None:
    """插件工具必须落在 module:<插件id>.* 下，否则装两个插件就会撞名。"""
    package = build_plugin(tmp_path, tool_id="module:other_thing.echo")

    statuses = checks_of(package)
    assert statuses["工具命名"] == FAIL
    assert "module:demo_plugin." in details_of(package)["工具命名"]


def test_malformed_tool_id_is_caught(tmp_path: Path) -> None:
    """形态非法的 id 在 `@tool` 装饰时就炸 —— 也就是 import 阶段，早于装配。

    这是有意的 fail-fast：与其等到运行时模型调错工具，不如插件一加载就拒绝。
    """
    package = build_plugin(tmp_path, tool_id="demo_plugin:echo")

    lines: list[str] = []
    assert run(package, lines.append) == 1
    assert "工具 id 必须形如" in "\n".join(lines)


def test_empty_tool_description_is_caught(tmp_path: Path) -> None:
    package = build_plugin(tmp_path)
    (package / "plugin.py").write_text(
        "from typing import Any\n"
        "from apexpilot.agentkit import register_tools, tool\n"
        "from .manifest import MANIFEST\n\n"
        "@tool(id='module:demo_plugin.echo')\n"
        "def echo(text: str) -> dict[str, Any]:\n"
        '    return {"echo": text}\n\n'
        "TOOLS = (echo,)\n\n"
        "def register(app):\n"
        "    app.ctx.modules.register(MANIFEST)\n"
        "    register_tools(app.ctx.tool_registry, TOOLS)\n",
        encoding="utf-8",
    )

    statuses = checks_of(package)
    assert statuses["工具描述"] == FAIL


def test_missing_readme_is_a_warning_not_a_failure(tmp_path: Path) -> None:
    package = build_plugin(tmp_path, readme=False)

    statuses = checks_of(package)
    assert statuses["README"] == WARN
    assert FAIL not in statuses.values()


def test_enabled_by_default_is_flagged(tmp_path: Path) -> None:
    package = build_plugin(tmp_path, enabled=True)

    statuses = checks_of(package)
    assert statuses["默认启用"] == WARN


@pytest.mark.parametrize("broken,expected_fail", [("abi", "ABI 兼容"), ("tool", "工具命名")])
def test_each_violation_names_the_broken_item(
    tmp_path: Path, broken: str, expected_fail: str
) -> None:
    """每种破坏都必须指向具体那一条 —— 不能笼统报「插件有问题」。"""
    if broken == "abi":
        package = build_plugin(tmp_path, abi="99.0")
    else:
        package = build_plugin(tmp_path, tool_id="module:other.echo")

    assert checks_of(package)[expected_fail] == FAIL
