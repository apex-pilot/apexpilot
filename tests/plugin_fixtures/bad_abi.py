"""不合格：ABI 远高于宿主。"""

from __future__ import annotations

from typing import Any

from apexpilot.kernel import ModuleManifest

MANIFEST = ModuleManifest(id="fixture_bad_abi", version="0.1.0", abi="99.0")
TOOLS: tuple[object, ...] = ()


def register(app: Any) -> None:  # pragma: no cover - 不应该被调用
    raise AssertionError("ABI 不兼容时不应调到 register")
