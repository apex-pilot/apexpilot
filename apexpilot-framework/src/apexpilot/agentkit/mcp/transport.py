"""MCP 传输层的统一抽象。

形状选的是**消息流**而不是 request/response，原因是三种传输的消息流向不一样：

- ``stdio``：全双工，写一行读一行；
- **Streamable HTTP**：响应在 POST 的响应体里，而且可能是一串 SSE 事件；
- **HTTP+SSE（旧版）**：POST 只负责投递，响应从**另一条长连接**流回来。

如果抽象成 ``request(msg) -> response``，第三种根本装不下（POST 的响应体是空的）。
所以这里只约定「怎么发」和「收到的消息从哪来」，``id`` ↔ 响应 的关联由
:class:`~apexpilot.agentkit.mcp.client.MCPClient` 负责——它对所有传输都一样。
"""

from __future__ import annotations

import logging
from typing import Any, AsyncIterator, Mapping, Protocol, runtime_checkable

__all__ = ("Transport",)

_log = logging.getLogger("apexpilot.agentkit.mcp")


@runtime_checkable
class Transport(Protocol):
    """一条 MCP 连接。实现者只需保证四件事。"""

    async def start(self) -> None: ...

    async def send(self, message: Mapping[str, Any]) -> None: ...

    def messages(self) -> AsyncIterator[Mapping[str, Any]]:
        """收到的所有消息（不分请求）。只应被消费一次。"""
        ...

    async def close(self) -> None: ...


def parse_line(raw: str) -> Mapping[str, Any] | None:
    """把一行文本解析成 JSON-RPC 消息；不是合法消息就返回 ``None``。

    为什么不直接抛：stdio 那条流是对面子进程的 stdout，任何一行都可能是它顺手打的
    日志。把日志行当成协议错误会让整条连接立刻不可用——而实际上只是吵了一句。
    """
    import json

    line = raw.strip()
    if not line:
        return None
    try:
        parsed = json.loads(line)
    except ValueError:
        _log.debug("MCP 流里出现非 JSON 行，已忽略：%r", line[:200])
        return None
    if not isinstance(parsed, Mapping):
        _log.debug("MCP 流里出现非对象消息，已忽略：%r", line[:200])
        return None
    return parsed
