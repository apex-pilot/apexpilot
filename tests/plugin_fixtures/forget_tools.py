"""不合格：register 登记了 manifest，却忘了注册工具。"""

from __future__ import annotations

from typing import Any

from apexpilot.agentkit import tool
from apexpilot.kernel import SUPPORTED_ABI, ModuleManifest

MANIFEST = ModuleManifest(
    id="fixture_forget_tools",
    version="0.1.0",
    abi=f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}",
)


@tool(id="module:fixture_forget_tools.ghost", description="永远注册不上的工具")
def ghost() -> dict[str, bool]:
    """幽灵工具。"""
    return {"ok": True}


TOOLS = (ghost,)


def register(app: Any) -> None:
    app.ctx.modules.register(MANIFEST)
