"""不合格：register 只注册工具，忘记登记 manifest。"""

from __future__ import annotations

from typing import Any

from apexpilot.agentkit import register_tools, tool
from apexpilot.kernel import SUPPORTED_ABI, ModuleManifest

MANIFEST = ModuleManifest(
    id="fixture_no_manifest",
    version="0.1.0",
    abi=f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}",
)


@tool(id="module:fixture_no_manifest.tool", description="工具在，manifest 不在")
def orphan() -> dict[str, bool]:
    """孤儿工具。"""
    return {"ok": True}


TOOLS = (orphan,)


def register(app: Any) -> None:
    register_tools(app.ctx.tool_registry, TOOLS)
