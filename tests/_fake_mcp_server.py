"""一个最小的 MCP server（stdio），只服务测试。

行为按 ``tools/call`` 的 name 分支：

- ``echo``：回显 ``text``
- ``fail``：返回 ``isError: true``（工具业务失败，不是协议错）
- ``boom``：返回 JSON-RPC error（调用本身不成立）
- ``slow``：睡 1 秒（测超时）
"""

from __future__ import annotations

import json
import sys
import time

TOOLS = [
    {
        "name": "echo",
        "description": "原样回显输入文本",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "fail",
        "description": "总是失败的工具",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "boom",
        "description": "引发协议错误",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "slow",
        "description": "很慢",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def reply(request_id, result):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}) + "\n")
    sys.stdout.flush()


def fail(request_id, code, message):
    sys.stdout.write(
        json.dumps(
            {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
        )
        + "\n"
    )
    sys.stdout.flush()


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        method = message.get("method")
        request_id = message.get("id")

        if method == "initialize":
            reply(
                request_id,
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fake-mcp", "version": "0.1.0"},
                },
            )
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            reply(request_id, {"tools": TOOLS})
        elif method == "tools/call":
            params = message.get("params") or {}
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if name == "echo":
                reply(
                    request_id,
                    {"content": [{"type": "text", "text": str(arguments.get("text", ""))}]},
                )
            elif name == "fail":
                reply(request_id, {"content": [{"type": "text", "text": "炸了"}], "isError": True})
            elif name == "boom":
                fail(request_id, -32602, "参数不对")
            elif name == "slow":
                time.sleep(1.0)
                reply(request_id, {"content": [{"type": "text", "text": "终于好了"}]})
            else:
                fail(request_id, -32601, f"没有工具 {name}")
        else:
            fail(request_id, -32601, f"客户端不处理 {method}")


if __name__ == "__main__":
    main()
