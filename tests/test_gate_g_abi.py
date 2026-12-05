"""G-ABI 门禁：故意写错 ABI，**只凭报错**就能定位并修好，全程不改宿主源码。

实施方案 §10 把这条列为「人工试跑」，理由是它断言的是**信息质量**而不是行为——
「不兼容时只返回加载失败」这种实现，功能测试永远是绿的。但信息质量也能被机器检验：
报错里必须读出四样东西，缺一样就等于把定位工作推给读源码的人。

1. 插件声明了什么 ABI；
2. 宿主当前是什么 ABI；
3. 为什么拒（major 超前？还是超出保留期？）；
4. 怎么办（remedy 要具体到可执行，不能是「联系管理员」）。

然后真的演示一遍「从红到绿」：同一个插件，只把 `abi` 从 `99.0` 改成 `1.0`（**不动宿主
一行代码**），再装一次必须成功、工具必须可用。这条如果只会红不会绿，说明报错指向错了。
"""

from __future__ import annotations

import importlib
import sys
from typing import Any

from apexpilot.kernel import (
    SUPPORTED_ABI,
    PluginLoader,
    PluginStage,
    Settings,
    create_app,
)

BAD_ABI = "plugin_fixtures.bad_abi"

_BAD_SOURCE = '''"""故意写错 ABI 的插件：99.0 远超宿主。"""

from __future__ import annotations

from typing import Any

from apexpilot.kernel import ModuleManifest

MANIFEST = ModuleManifest(id="fixture_abi_iter", version="0.1.0", abi="99.0")
TOOLS: tuple[object, ...] = ()


def register(app: Any) -> None:  # pragma: no cover - 不应被调用
    raise AssertionError("ABI 不兼容时不应调到 register")
'''

_GOOD_SOURCE = '''"""同一个插件，只把 abi 改成与宿主一致。"""

from __future__ import annotations

from typing import Any

from apexpilot.agentkit import register_tools, tool
from apexpilot.kernel import ModuleManifest

MANIFEST = ModuleManifest(id="fixture_abi_iter", version="0.1.0", abi="1.0")


@tool(id="module:fixture_abi_iter.echo", description="回显")
def echo(text: str) -> dict[str, Any]:
    """回显。"""
    return {"echo": text}


TOOLS = (echo,)


def register(app: Any) -> None:
    app.ctx.modules.register(MANIFEST)
    register_tools(app.ctx.tool_registry, TOOLS)
'''


def _app() -> Any:
    return create_app(Settings(app_name="gate-a-abi").validate())


def _host_abi_text() -> str:
    return f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}"


def test_bad_abi_report_is_actionable_without_reading_source() -> None:
    """四要素齐全：谁的 ABI、宿主的 ABI、为什么拒、怎么办。"""
    app = _app()
    report = PluginLoader(app).load(BAD_ABI)

    assert report.ok is False
    assert report.stage is PluginStage.ABI

    text = f"{report.reason} {report.remedy}"
    assert "99.0" in text, f"报错没告诉用户插件声明了什么：{text}"
    assert _host_abi_text() in text, f"报错没告诉用户宿主是什么 ABI：{text}"
    assert report.remedy.strip(), "没有 remedy，用户只能去读源码"
    # remedy 要具体：出现「改插件」「升级宿主」这类动作词之一，而不是泛泛的提示
    assert any(word in report.remedy for word in ("改为", "升级", "abi", "ABI")), report.remedy


def test_abi_rejection_leaves_no_trace() -> None:
    """拒载必须零残留：工具没进注册表、模块没进清单。"""
    app = _app()
    loader = PluginLoader(app)
    report = loader.load(BAD_ABI)

    assert report.ok is False
    assert not app.ctx.tool_registry.has("module:fixture_bad_abi.echo")
    assert "fixture_bad_abi" not in {item.id for item in app.ctx.modules.all_manifests()}
    assert loader.loaded_ids == ()


def test_fixing_only_the_plugin_abi_makes_it_load(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """从红到绿：同一个插件只改 abi，宿主一行不动。

    这是 G-ABI 的合格线——如果修好插件还得改宿主，那这条门禁等于没通过。
    """
    module_file = tmp_path / "abi_iter.py"
    module_file.write_text(_BAD_SOURCE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    app = _app()
    loader = PluginLoader(app)

    first = loader.load("abi_iter")
    assert first.ok is False, "写错 ABI 的插件不该装上"
    assert first.stage is PluginStage.ABI

    # 只改插件的 abi，然后让 Python 重新读这个文件
    module_file.write_text(_GOOD_SOURCE, encoding="utf-8")
    sys.modules.pop("abi_iter", None)
    importlib.invalidate_caches()

    second = loader.load("abi_iter")
    assert second.ok, f"改成兼容 ABI 后仍然失败：{second.stage} {second.reason}"
    assert second.module_id == "fixture_abi_iter"
    assert app.ctx.tool_registry.has("module:fixture_abi_iter.echo")
    # 扁平名（MCP / 外部调用看到的名字）也要对上：``:``→``_``、``.``→``__``
    assert "module_fixture_abi_iter__echo" in second.tools


def test_remedy_names_both_directions() -> None:
    """修法必须两条路都给：要么插件降 ABI，要么宿主升 ABI。

    只给一条的话，用户在自己无权改的那一侧会卡死（插件是别人发的时候就常见）。
    """
    report = PluginLoader(_app()).load(BAD_ABI)
    remedy = report.remedy
    assert "插件" in remedy
    assert "宿主" in remedy
