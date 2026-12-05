"""合格插件 #2：用来验「两个插件互不影响」。"""

from __future__ import annotations

from typing import Any

from apexpilot.agentkit import register_tools, tool
from apexpilot.kernel import SUPPORTED_ABI, ModuleManifest

MANIFEST = ModuleManifest(
    id="fixture_second",
    version="0.1.0",
    abi=f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}",
    description="第二个测试插件",
)


@tool(id="module:fixture_second.now", description="现在")
def now() -> dict[str, str]:
    """返回固定字符串，不依赖时间便于断言。"""
    return {"now": "fixed"}


TOOLS = (now,)


def register(app: Any) -> None:
    app.ctx.modules.register(MANIFEST)
    register_tools(app.ctx.tool_registry, TOOLS)
