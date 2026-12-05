"""不合格：MANIFEST 是个 dict，不是 ModuleManifest。"""

from __future__ import annotations

from typing import Any

MANIFEST: Any = {"id": "fixture_fake", "version": "0.1.0", "abi": "1.0"}
TOOLS: tuple[object, ...] = ()


def register(app: Any) -> None:  # pragma: no cover - 不应该被调用
    raise AssertionError("MANIFEST 不是 ModuleManifest 时不应调到 register")
