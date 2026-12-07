"""MCP 客户端的异常分类。

四类必须分开，因为**上层该做的事不同**：

- :class:`MCPToolError`：工具自己说它失败了（``isError: true``）。这是**正常业务结果**，
  要交给模型看——它可能换个参数重试，和工具参数校验失败返回 ``ok=False`` 是同一个道理。
- :class:`MCPProtocolError`：JSON-RPC 层的 error 对象（参数不对、方法不存在）。
  这是「你调错了」，不该被模型当成工具失败自己纠正。
- :class:`MCPConnectionError`：子进程退出、流断了、HTTP 连不上。链路坏了，要考虑重连或降级。
- :class:`MCPTimeoutError`：等太久。

把 ``isError`` 也抛成异常，等于剥夺 Agent 自我纠正的机会；把协议错误吞成工具失败，
又会让模型对着一条写错的调用反复重试。
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

__all__ = (
    "MCPConnectionError",
    "MCPError",
    "MCPProtocolError",
    "MCPTimeoutError",
    "MCPToolError",
)


class MCPError(Exception):
    """MCP 客户端错误基类。"""


class MCPConnectionError(MCPError):
    """链路不可用：进程退出、EOF、连接被拒。"""


class MCPTimeoutError(MCPError):
    """单次请求超时。"""

    def __init__(self, method: str, timeout: float) -> None:
        self.method = method
        self.timeout = timeout
        super().__init__(f"MCP 请求 {method} 超时（{timeout}s）")


class MCPProtocolError(MCPError):
    """JSON-RPC error 对象：调用本身不成立（不是工具的业务失败）。"""

    def __init__(
        self,
        code: int,
        message: str,
        *,
        data: Any = None,
        method: Optional[str] = None,
    ) -> None:
        self.code = code
        self.raw_message = message
        self.data = data
        self.method = method
        where = f"（{method}）" if method else ""
        super().__init__(f"MCP 协议错误{where} [{code}] {message}")


class MCPToolError(MCPError):
    """工具执行失败（``isError: true``）——**业务结果**，不是链路故障。

    ``text`` 是服务端返回的可读说明，原样保留：模型要看到它才知道下一步怎么改。
    """

    def __init__(self, tool: str, text: str) -> None:
        self.tool = tool
        self.text = text or "（服务端未提供说明）"
        super().__init__(f"MCP 工具 {tool} 执行失败：{self.text}")

    @classmethod
    def from_result(cls, tool: str, result: Mapping[str, Any]) -> "Optional[MCPToolError]":
        """从 ``tools/call`` 的返回体里造一个；不是失败则返回 ``None``。"""
        if not result.get("isError"):
            return None
        return cls(tool, _text_of(result))


def _text_of(result: Mapping[str, Any]) -> str:
    """把 ``content`` 里的文本块拼起来（非文本块忽略，不假装支持）。"""
    parts: list[str] = []
    for block in result.get("content") or ():
        if isinstance(block, Mapping) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
    return "\n".join(parts)
