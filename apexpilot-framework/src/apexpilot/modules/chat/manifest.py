"""模块自描述。

``abi`` 取自内核常量而不是写死字符串：写死的话内核升 ABI 时这里会静默过期，
而 ABI 不匹配应当在装配期就被拒。
"""

from __future__ import annotations

from apexpilot.kernel import ModuleManifest
from apexpilot.kernel.abi import SUPPORTED_ABI

#: 本模块对接的宿主 ABI
ABI = f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}"

MANIFEST = ModuleManifest(
    id="chat",
    version="0.1.0",
    abi=ABI,
    provides=("chat.conversation", "chat.history"),
    enabled_by_default=False,
    description="会话与消息：只追加的消息账本 + seq 游标翻页 + 与 Agent 串成流式对话",
)
