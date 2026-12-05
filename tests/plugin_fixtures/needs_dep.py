"""不合格：依赖了未登记的模块。"""

from __future__ import annotations

from typing import Any

from apexpilot.kernel import SUPPORTED_ABI, ModuleManifest

MANIFEST = ModuleManifest(
    id="fixture_needs_dep",
    version="0.1.0",
    abi=f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}",
    requires=("module_that_does_not_exist",),
)
TOOLS: tuple[object, ...] = ()


def register(app: Any) -> None:  # pragma: no cover - 预检就该拦下
    app.ctx.modules.register(MANIFEST)
