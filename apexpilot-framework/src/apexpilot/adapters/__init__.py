"""可替换实现层。

与 ``kernel`` / ``agentkit`` 不同，这一层**允许**引入第三方依赖（作为 extras），
因为它是宿主环境的适配器，不是核心。

目前只有 ``http``。
"""

from __future__ import annotations

__all__: tuple[str, ...] = ()
