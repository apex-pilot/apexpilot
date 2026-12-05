"""合格示例插件：契约三件齐全，命名空间属于自己的模块。"""

from __future__ import annotations

from typing import Any

from apexpilot.agentkit import register_tools, tool
from apexpilot.kernel import SUPPORTED_ABI, ModuleManifest

MANIFEST = ModuleManifest(
    id="demo_hello",
    version="0.1.0",
    abi=f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}",
    description="demo 示例插件：只提供一个打招呼工具",
    enabled_by_default=False,
)


@tool(id="module:demo_hello.greet", description="向某个名字打招呼")
def greet(name: str) -> dict[str, str]:
    """打招呼。

    Args:
        name: 名字
    """
    return {"greeting": f"你好，{name}"}


TOOLS = (greet,)


def register(app: Any) -> None:
    """标准装配：先登记 manifest，再注册工具。"""
    app.ctx.modules.register(MANIFEST)
    register_tools(app.ctx.tool_registry, TOOLS)
