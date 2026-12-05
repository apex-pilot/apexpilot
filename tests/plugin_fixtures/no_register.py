"""不合格：没有 register。"""

from __future__ import annotations

from apexpilot.kernel import SUPPORTED_ABI, ModuleManifest

MANIFEST = ModuleManifest(
    id="fixture_no_register",
    version="0.1.0",
    abi=f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}",
)
TOOLS: tuple[object, ...] = ()
