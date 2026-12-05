"""模块自描述。

``abi`` 取自内核常量而不是写死字符串：写死的话内核升 ABI 时这里会静默过期。
"""

from __future__ import annotations

from apexpilot.kernel import ModuleManifest
from apexpilot.kernel.abi import SUPPORTED_ABI

#: 本模块对接的宿主 ABI
ABI = f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}"

MANIFEST = ModuleManifest(
    id="connector",
    version="0.1.0",
    abi=ABI,
    provides=("connector.receive", "connector.deliver"),
    enabled_by_default=False,
    description=(
        "连接器：外部通道消息收成统一模型（入站幂等）+ 按通道投递（凭证注入 + 熔断）"
    ),
)
