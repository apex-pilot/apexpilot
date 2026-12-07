"""Streamable HTTP 传输的契约。

用本地 ``ThreadingHTTPServer`` 当对端，覆盖三件只有真 HTTP 才会暴露的事：

1. 响应体**两种 content-type** 都要认（``application/json`` 一次性、``text/event-stream`` 流式）；
2. ``Mcp-Session-Id`` 由传输层自己带上（上层客户端不该知道它）；
3. 通知（无 ``id``）的响应体是空的，**不能说成「响应体不是合法 JSON-RPC」**。
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from apexpilot.agentkit.mcp import MCPClient, MCPProtocolError, StreamableHttpTransport

SESSION = "sess-1"


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:  # noqa: D102 - 静音测试输出
        pass

    def _json(self, payload: Any, *, headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _sse(self, *messages: Any) -> None:
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for message in messages:
            self.wfile.write(f"data: {json.dumps(message)}\n\n".encode())
        self.wfile.flush()

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        length = int(self.headers.get("content-length") or 0)
        message = json.loads(self.rfile.read(length) or b"{}")
        method = message.get("method")
        request_id = message.get("id")

        if method == "initialize":
            self._json(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "http-fake", "version": "1"},
                    },
                },
                headers={"Mcp-Session-Id": SESSION},
            )
        elif method == "notifications/initialized":
            # 通知的回包是空的 —— 实测过：把它当 JSON 解析会凭空造一个连接错误
            self.send_response(202)
            self.end_headers()
        elif method == "tools/list":
            if self.headers.get("mcp-session-id") != SESSION:
                self._json(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32600, "message": "缺少会话"},
                    }
                )
                return
            self._json(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "tools": [
                            {
                                "name": "echo",
                                "description": "回显",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {"text": {"type": "string"}},
                                    "required": ["text"],
                                },
                            }
                        ]
                    },
                }
            )
        elif method == "tools/call":
            # 故意用 SSE 回：验证 content-type 分派
            self._sse(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"content": [{"type": "text", "text": "via-sse"}]},
                }
            )
        else:
            self._json(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": f"不支持 {method}"},
                }
            )

    def do_DELETE(self) -> None:  # noqa: N802
        self.send_response(204)
        self.end_headers()


@pytest.fixture()
def endpoint():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}/mcp"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


async def test_json_and_sse_responses_in_one_session(endpoint: str) -> None:
    client = MCPClient(StreamableHttpTransport(endpoint), name="web")
    async with client:
        assert client.server_info["name"] == "http-fake"
        tools = await client.list_tools()  # JSON 响应
        assert [t["name"] for t in tools] == ["echo"]
        assert await client.call_tool("echo", {"text": "hi"}) == "via-sse"  # SSE 响应


async def test_session_header_is_sent_after_initialize(endpoint: str) -> None:
    """桩在缺会话时回 JSON-RPC error：能拿到工具就说明头带对了。"""
    client = MCPClient(StreamableHttpTransport(endpoint), name="web")
    async with client:
        tools = await client.list_tools()
        assert tools, "没有拿到工具，说明 Mcp-Session-Id 没带上"


async def test_unknown_method_is_protocol_error(endpoint: str) -> None:
    client = MCPClient(StreamableHttpTransport(endpoint), name="web")
    async with client:
        with pytest.raises(MCPProtocolError) as info:
            await client.request("resources/list")
        assert info.value.code == -32601
