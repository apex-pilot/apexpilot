"""MCP 服务端：把 app 的工具按 manifest 白名单暴露给 MCP 客户端。

三种传输共用同一个 :class:`MCPServer`：
``stdio``（``serve_stdio``）、Streamable HTTP（``mount_streamable``）、
旧版 HTTP+SSE（``mount_sse``）。
"""

from __future__ import annotations

from ..jsonrpc import JsonRpcError, error_response, parse_message, response
from .http import mount_sse, mount_streamable
from .server import LATEST_PROTOCOL_VERSION, PROTOCOL_VERSIONS, MCPServer
from .stdio import serve_stdio

__all__ = (
    "LATEST_PROTOCOL_VERSION",
    "PROTOCOL_VERSIONS",
    "JsonRpcError",
    "MCPServer",
    "error_response",
    "mount_sse",
    "mount_streamable",
    "parse_message",
    "response",
    "serve_stdio",
)
