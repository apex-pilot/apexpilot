"""不合格：register 注册一个工具之后抛异常——留下半成品的典型场景。"""

from __future__ import annotations

from typing import Any

from apexpilot.agentkit import register_tools, tool
from apexpilot.kernel import SUPPORTED_ABI, ModuleManifest

MANIFEST = ModuleManifest(
    id="fixture_boom",
    version="0.1.0",
    abi=f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}",
)


@tool(id="module:fixture_boom.first", description="注册成功后再失败")
def first() -> dict[str, bool]:
    """先注册的工具。"""
    return {"ok": True}


TOOLS = (first,)


def register(app: Any) -> None:
    """先登记 manifest、再注册工具，然后故意抛错。"""
    app.ctx.modules.register(MANIFEST)
    register_tools(app.ctx.tool_registry, TOOLS)
    raise RuntimeError("装配到一半崩了")
