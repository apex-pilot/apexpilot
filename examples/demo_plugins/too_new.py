"""不合格示例插件：ABI 远高于宿主。

用来在面板上真实演示「拒载 + 为什么拒 + 怎么改」，而不是让人相信一段文字描述。

``register`` 里故意抛 AssertionError：如果加载器没在预检阶段拦下，面板上会直接
报出这条断言，一眼就能看出「本该在预检拦下的东西漏到了 register」。
"""

from __future__ import annotations

from typing import Any

from apexpilot.kernel import ModuleManifest

MANIFEST = ModuleManifest(
    id="demo_too_new",
    version="9.0.0",
    abi="99.0",
    description="演示 ABI 不兼容被拒",
)
TOOLS: tuple[object, ...] = ()


def register(app: Any) -> None:
    """不该被调用。"""
    raise AssertionError("ABI 不兼容时不应走到 register——说明预检顺序写错了")
