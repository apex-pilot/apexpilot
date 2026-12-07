"""旧版 HTTP+SSE 传输的契约。

这个协议的形态最容易写错：**POST 只负责投递，结果从另一条长连接回来**。所以桩必须
真的分两条连接——一条 GET 挂着推消息，一条 POST 收请求回 202。用 mock 验证不出
「POST 的响应体是空的」这件事。
"""

from __future__ import annotations

import json
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from apexpilot.agentkit.mcp import LegacySseTransport, MCPClient

_SESSIONS: dict[str, queue.Queue[Any]] = {}
_LOCK = threading.Lock()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: Any) -> None:  # noqa: D102
        pass

    def do_GET(self) -> None:  # noqa: N802
        if not self.path.startswith("/sse"):
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.end_headers()
        # 相对路径 —— 客户端必须 urljoin 才能投递成功
        self.wfile.write(b"event: endpoint\ndata: /messages?sessionId=s1\n\n")
        self.wfile.flush()

        channel: queue.Queue[Any] = queue.Queue()
        with _LOCK:
            _SESSIONS["s1"] = channel
        try:
            while True:
                item = channel.get()
                if item is None:
                    break
                self.wfile.write(f"data: {json.dumps(item)}\n\n".encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("content-length") or 0)
        message = json.loads(self.rfile.read(length) or b"{}")
        method = message.get("method")
        request_id = message.get("id")

        if method == "initialize":
            reply = {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "sse-fake", "version": "1"},
                },
            }
        elif method == "tools/list":
            reply = {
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
        elif method == "tools/call":
            reply = {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"content": [{"type": "text", "text": "via-legacy-sse"}]},
            }
        elif method == "notifications/initialized":
            reply = None
        else:
            reply = {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32601, "message": f"不支持 {method}"},
            }

        if reply is not None:
            with _LOCK:
                channel = _SESSIONS.get("s1")
            if channel is not None:
                channel.put(reply)

        # 旧版协议：POST 回 202 空体，结果从长连接走
        self.send_response(202)
        self.send_header("content-length", "0")
        self.end_headers()


@pytest.fixture()
def endpoint():
    _SESSIONS.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}/sse"
    finally:
        with _LOCK:
            channel = _SESSIONS.get("s1")
        if channel is not None:
            channel.put(None)
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


async def test_results_come_back_on_the_long_connection(endpoint: str) -> None:
    client = MCPClient(LegacySseTransport(endpoint, timeout=10.0), name="legacy")
    async with client:
        assert client.server_info["name"] == "sse-fake"
        tools = await client.list_tools()
        assert [t["name"] for t in tools] == ["echo"]
        assert await client.call_tool("echo", {"text": "hi"}) == "via-legacy-sse"


async def test_endpoint_relative_path_is_resolved(endpoint: str) -> None:
    """桩把 endpoint 写成 ``/messages``：没做 urljoin 的话 POST 会打到不存在的地址。"""
    client = MCPClient(LegacySseTransport(endpoint, timeout=10.0), name="legacy")
    async with client:
        assert await client.request("tools/list")
