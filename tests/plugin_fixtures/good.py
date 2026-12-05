"""合格插件：契约三件齐全，工具命名空间正确。"""

from __future__ import annotations

from typing import Any

from apexpilot.agentkit import register_tools, tool
from apexpilot.kernel import SUPPORTED_ABI, ModuleManifest

MANIFEST = ModuleManifest(
    id="fixture_good",
    version="0.1.0",
    abi=f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}",
    description="测试用合格插件",
)


@tool(id="module:fixture_good.echo", description="回显")
def echo(text: str) -> dict[str, Any]:
    """回显。

    Args:
        text: 要回显的文本
    """
    return {"echo": text}


TOOLS = (echo,)


def register(app: Any) -> None:
    """标准装配：登记 manifest + 注册工具。"""
    app.ctx.modules.register(MANIFEST)
    register_tools(app.ctx.tool_registry, TOOLS)
