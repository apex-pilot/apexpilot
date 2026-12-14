"""对话模块：会话与消息的对外封装。

存储实现在 ``apexpilot.kernel.chat``（L0，只用标准库）；这里只做编排。
"""

from __future__ import annotations

from apexpilot.modules.chat.manifest import MANIFEST
from apexpilot.modules.chat.service import (
    HISTORY_WINDOW,
    ChatEvent,
    ChatPage,
    ChatService,
)

__all__ = ("HISTORY_WINDOW", "MANIFEST", "ChatEvent", "ChatPage", "ChatService")
