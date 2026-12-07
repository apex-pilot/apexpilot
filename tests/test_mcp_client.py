"""MCP 客户端（stdio 传输）的契约。

用 ``tests/_fake_mcp_server.py`` 当对端：一个真实子进程 + 真实 stdio 分帧，不是 mock。
重点覆盖**四类错误的区分**——把 ``isError`` 当协议错、或把协议错吞成工具失败，都会让
上层（尤其是 Agent 自我纠正）做错决策。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from apexpilot.agentkit.mcp import (
    MCPClient,
    MCPConnectionError,
    MCPProtocolError,
    MCPTimeoutError,
    MCPToolError,
    StdioTransport,
    mcp_tools,
)

FAKE = str(Path(__file__).with_name("_fake_mcp_server.py"))


def transport(name: str = "demo", **kwargs) -> StdioTransport:
    return StdioTransport([sys.executable, FAKE], **kwargs)


def client(**kwargs) -> MCPClient:
    return MCPClient(transport(), name="demo", **kwargs)


# ------------------------------------------------------------------ 握手与工具


async def test_handshake_and_server_info() -> None:
    async with client() as c:
        assert c.server_info["name"] == "fake-mcp"
        assert "tools" in c.capabilities
        assert c.protocol_version == "2024-11-05"


async def test_list_tools() -> None:
    async with client() as c:
        tools = await c.list_tools()
        names = [t["name"] for t in tools]
        assert names == ["echo", "fail", "boom", "slow"]
        assert tools[0]["inputSchema"]["required"] == ["text"]


async def test_call_tool_returns_text() -> None:
    async with client() as c:
        assert await c.call_tool("echo", {"text": "你好"}) == "你好"


# ------------------------------------------------------------------ 四类错误


async def test_iserror_becomes_tool_error_not_protocol_error() -> None:
    """工具说它失败了 —— 这是业务结果，要让模型看到并有机会改参数重试。"""
    async with client() as c:
        with pytest.raises(MCPToolError) as info:
            await c.call_tool("fail")
        assert info.value.tool == "fail"
        assert "炸了" in info.value.text


async def test_jsonrpc_error_becomes_protocol_error() -> None:
    """调用本身不成立（参数不对）—— 不该被当成工具业务失败。"""
    async with client() as c:
        with pytest.raises(MCPProtocolError) as info:
            await c.call_tool("boom")
        assert info.value.code == -32602


async def test_timeout() -> None:
    async with client(timeout=0.2) as c:
        with pytest.raises(MCPTimeoutError):
            await c.call_tool("slow")


async def test_request_after_close_is_a_connection_error() -> None:
    c = client()
    await c.start()
    await c.close()
    with pytest.raises(MCPConnectionError):
        await c.request("tools/list")


async def test_server_without_tools_capability_is_rejected_at_handshake() -> None:
    """能力协商失败要在 start() 就暴露，不能等第一次调工具。"""
    script = (
        "import json,sys\n"
        "for line in sys.stdin:\n"
        "    m=json.loads(line)\n"
        "    if m.get('method')=='initialize':\n"
        "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':m['id'],"
        "'result':{'protocolVersion':'2024-11-05','capabilities':{},"
        "'serverInfo':{'name':'no-tools'}}})+'\\n'); sys.stdout.flush()\n"
    )
    bad = MCPClient(StdioTransport([sys.executable, "-c", script]), name="bad")
    with pytest.raises(MCPProtocolError, match="不支持 tools"):
        await bad.start()


async def test_process_death_surfaces_as_connection_error() -> None:
    """子进程直接退出：等待中的请求要拿到连接错误，而不是永远挂着。"""
    script = "import sys\nsys.exit(1)\n"
    dead = MCPClient(StdioTransport([sys.executable, "-c", script]), name="dead", timeout=5.0)
    with pytest.raises(MCPConnectionError):
        await dead.start()


# ------------------------------------------------------------------ 包成工具


async def test_mcp_tools_become_toolspecs() -> None:
    async with client() as c:
        specs = await mcp_tools(c)
        assert [s.id for s in specs] == [
            "mcp:demo.echo",
            "mcp:demo.fail",
            "mcp:demo.boom",
            "mcp:demo.slow",
        ]
        echo = next(s for s in specs if s.id == "mcp:demo.echo")
        assert echo.parameters["required"] == ["text"]

        result = await echo.ainvoke({"text": "走通了"})
        assert result.ok is True
        assert result.value == "走通了"


async def test_tool_error_is_swallowed_into_toolresult_not_raised() -> None:
    """工具失败到了 ToolSpec 这层要变成 ok=False：Agent 的 ReAct 靠它自我纠正。"""
    async with client() as c:
        specs = await mcp_tools(c)
        fail = next(s for s in specs if s.id == "mcp:demo.fail")
        result = await fail.ainvoke({})
        assert result.ok is False
        assert "炸了" in (result.error or "")


async def test_only_whitelist() -> None:
    async with client() as c:
        specs = await mcp_tools(c, only=["echo"])
        assert [s.id for s in specs] == ["mcp:demo.echo"]
