"""MCP **客户端**：把外部 MCP server 的工具接进来给 Agent 用。

与服务端（:mod:`apexpilot.gateway.mcp`）是两个方向：那边是我们对别人暴露工具，
这边是我们消费别人的工具。两者共用 JSON-RPC 信封，但生命周期完全不同——服务端
是「挂到 HTTP 上」，客户端是「连着一个长驻进程或远端端点」。

分层：

- :class:`Transport`：消息怎么搬（stdio / Streamable HTTP / 旧版 HTTP+SSE）
- :class:`MCPClient`：握手、请求/响应按 id 关联、取工具、调工具、resources/prompts、
  处理服务端反向发来的 ``sampling/createMessage``
- :func:`mcp_tools`：把远端工具包成 ``ToolSpec``，Agent 那边零改动
"""

from .client import MCPClient, Sampler, SamplingRequest, SamplingResult
from .errors import (
    MCPConnectionError,
    MCPError,
    MCPProtocolError,
    MCPTimeoutError,
    MCPToolError,
)
from .http_stream import StreamableHttpTransport
from .oauth import OAuthClient, OAuthError, OAuthToken, new_pkce_pair
from .sse import LegacySseTransport
from .stdio import StdioTransport
from .tools import mcp_tools
from .transport import Transport

__all__ = (
    "MCPClient",
    "MCPConnectionError",
    "MCPError",
    "MCPProtocolError",
    "MCPTimeoutError",
    "MCPToolError",
    "OAuthClient",
    "OAuthError",
    "OAuthToken",
    "Sampler",
    "SamplingRequest",
    "SamplingResult",
    "LegacySseTransport",
    "StdioTransport",
    "StreamableHttpTransport",
    "Transport",
    "mcp_tools",
    "new_pkce_pair",
)
