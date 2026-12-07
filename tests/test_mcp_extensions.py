"""MCP 客户端的扩展面（Q-27）：分页、快照、resources / prompts、sampling。

门禁断言：假 server 给 **21 个工具、每页 10 个**，两页取全且**无重复**（实际是 3 页：
10 + 10 + 1——最后一页只有 1 个，正是最容易漏掉的那种边界）。

sampling 是**反向**请求（server → client），所以这里的假 server 会主动往队列里塞请求；
早先 ``_dispatch`` 用「有没有 id」来区分请求与响应，会把这类请求直接丢掉，客户端与
服务端各自等到超时。这组用例就是守这条线的。
"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, List, Mapping, Optional

import pytest

from apexpilot.agentkit.mcp import (
    MCPClient,
    MCPProtocolError,
    SamplingRequest,
    SamplingResult,
)


class FakeServerTransport:
    """脚本化的 MCP server：按 method 回包，并能主动推 server → client 请求。"""

    def __init__(
        self,
        *,
        capabilities: Optional[Mapping[str, Any]] = None,
        tools: int = 0,
        page_size: int = 10,
        cursor_loop: bool = False,
        resources: Optional[List[str]] = None,
        prompts: Optional[List[str]] = None,
    ) -> None:
        self.capabilities = dict(capabilities if capabilities is not None else {"tools": {}})
        self.tools = [f"tool_{index:02d}" for index in range(tools)]
        self.page_size = page_size
        self.cursor_loop = cursor_loop
        self.resources = resources or []
        self.prompts = prompts or []
        self.requests: List[Mapping[str, Any]] = []
        self._queue: asyncio.Queue[Optional[Mapping[str, Any]]] = asyncio.Queue()
        self._server_id = 0

    # ---- Transport 协议
    async def start(self) -> None:
        return None

    async def close(self) -> None:
        await self._queue.put(None)

    async def send(self, message: Mapping[str, Any]) -> None:
        self.requests.append(dict(message))
        if message.get("method") is None:
            return  # 客户端对我们请求的回复
        if "id" not in message:
            return  # 通知，不回
        await self._queue.put(self._handle(message))

    async def messages(self) -> AsyncIterator[Mapping[str, Any]]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    # ---- 主动推请求（sampling 走这里）
    async def push(self, method: str, params: Mapping[str, Any]) -> None:
        self._server_id += 1
        await self._queue.put(
            {
                "jsonrpc": "2.0",
                "id": f"srv-{self._server_id}",
                "method": method,
                "params": dict(params),
            }
        )

    # ---- 行为
    def _handle(self, message: Mapping[str, Any]) -> Mapping[str, Any]:
        method = str(message.get("method"))
        params: Mapping[str, Any] = message.get("params") or {}
        request_id = message.get("id")

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": self.capabilities,
                    "serverInfo": {"name": "fake-server"},
                },
            }
        if method == "tools/list":
            if self.cursor_loop:
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"tools": [], "nextCursor": "same"},
                }
            start = int(params.get("cursor") or 0)
            page = self.tools[start : start + self.page_size]
            result: dict[str, Any] = {
                "tools": [{"name": name, "inputSchema": {"type": "object"}} for name in page]
            }
            if start + self.page_size < len(self.tools):
                result["nextCursor"] = str(start + self.page_size)
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        if method == "resources/list":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"resources": [{"uri": uri, "name": uri} for uri in self.resources]},
            }
        if method == "resources/read":
            uri = str(params.get("uri"))
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"contents": [{"uri": uri, "text": f"内容：{uri}"}]},
            }
        if method == "prompts/list":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"prompts": [{"name": name} for name in self.prompts]},
            }
        if method == "prompts/get":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "description": "假模板",
                    "messages": [
                        {
                            "role": "user",
                            "content": {"type": "text", "text": f"按 {params.get('name')} 渲染"},
                        }
                    ],
                },
            }
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": f"客户端不处理 {method}"},
        }

    def method_calls(self, method: str) -> List[Mapping[str, Any]]:
        return [item for item in self.requests if item.get("method") == method]


def client(transport: FakeServerTransport, **kwargs: Any) -> MCPClient:
    return MCPClient(transport, name="fake", **kwargs)


async def wait_for(predicate, *, tries: int = 100) -> Any:
    """等一个条件成立（后台任务处理请求是异步的，直接断言会偶发失败）。"""
    for _ in range(tries):
        result = predicate()
        if result:
            return result
        await asyncio.sleep(0.01)
    raise AssertionError("条件在超时前没成立")


# ---------------------------------------------------------------- 门禁：分页


async def test_tools_pagination_takes_all_three_pages_without_duplicates() -> None:
    """21 个工具、每页 10 个：10 + 10 + 1，取全且不重复。"""
    transport = FakeServerTransport(tools=21, page_size=10)
    async with client(transport) as c:
        tools = await c.list_tools()

    names = [item["name"] for item in tools]
    assert len(names) == 21
    assert len(set(names)) == 21  # 无重复
    assert sorted(names) == names  # 顺序也没乱
    assert len(transport.method_calls("tools/list")) == 3  # 三页


async def test_cursor_loop_is_rejected() -> None:
    """服务端一直回同一个 cursor：必须报错，而不是无限请求（线上最糟的一种挂法）。"""
    transport = FakeServerTransport(tools=21, page_size=10, cursor_loop=True)
    async with client(transport) as c:
        with pytest.raises(MCPProtocolError) as excinfo:
            await c.list_tools()
    assert "回环" in str(excinfo.value)


# ---------------------------------------------------------------- 工具快照


async def test_tools_are_snapshotted_and_refresh_refetches() -> None:
    """快照挡住"每轮重取"；refresh() 显式重取。"""
    transport = FakeServerTransport(tools=3)
    async with client(transport) as c:
        first = await c.list_tools()
        second = await c.list_tools()
        assert first == second
        assert len(transport.method_calls("tools/list")) == 1  # 第二次没发请求

        c.refresh()
        third = await c.list_tools()
        assert third == first
        assert len(transport.method_calls("tools/list")) == 2  # refresh 之后才重取

        explicit = await c.list_tools(refresh=True)
        assert explicit == first
        assert len(transport.method_calls("tools/list")) == 3


async def test_list_changed_notification_invalidates_snapshot() -> None:
    """服务端说工具变了：快照自动失效，不需要宿主记得调 refresh。"""
    transport = FakeServerTransport(tools=2)
    async with client(transport) as c:
        await c.list_tools()
        assert len(transport.method_calls("tools/list")) == 1

        await transport._queue.put({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
        await asyncio.sleep(0.02)  # 让 read loop 处理这条通知

        await c.list_tools()
        assert len(transport.method_calls("tools/list")) == 2


# ---------------------------------------------------------------- resources / prompts


async def test_resources_list_and_read() -> None:
    transport = FakeServerTransport(
        capabilities={"tools": {}, "resources": {}}, resources=["file:///a.md", "file:///b.md"]
    )
    async with client(transport) as c:
        listed = await c.list_resources()
        assert [item["uri"] for item in listed] == ["file:///a.md", "file:///b.md"]

        contents = await c.read_resource("file:///a.md")
    assert contents == ({"uri": "file:///a.md", "text": "内容：file:///a.md"},)


async def test_resources_require_capability_before_requesting() -> None:
    """没声明 resources 就本地拒：否则"空列表"会被误读成"它没有资源"。"""
    transport = FakeServerTransport(capabilities={"tools": {}})
    async with client(transport) as c:
        with pytest.raises(MCPProtocolError) as excinfo:
            await c.list_resources()
    assert "resources" in str(excinfo.value)
    assert transport.method_calls("resources/list") == []  # 一次请求都没发


async def test_prompts_list_and_get() -> None:
    transport = FakeServerTransport(
        capabilities={"tools": {}, "prompts": {}}, prompts=["release-check"]
    )
    async with client(transport) as c:
        listed = await c.list_prompts()
        assert [item["name"] for item in listed] == ["release-check"]

        prompt = await c.get_prompt("release-check", {"env": "prod"})
    assert prompt["messages"][0]["content"]["text"] == "按 release-check 渲染"
    # arguments 原样带上去了
    assert transport.method_calls("prompts/get")[0]["params"]["arguments"] == {"env": "prod"}


async def test_read_resource_rejects_empty_uri() -> None:
    transport = FakeServerTransport(capabilities={"tools": {}, "resources": {}})
    async with client(transport) as c:
        with pytest.raises(MCPProtocolError):
            await c.read_resource("  ")
    assert transport.method_calls("resources/read") == []


# ---------------------------------------------------------------- sampling（反向请求）


async def test_sampling_request_is_answered_by_our_model() -> None:
    """server 反向请求采样：我们的 sampler 被调用，结果按 MCP 形状回包。"""

    async def sampler(request: SamplingRequest) -> SamplingResult:
        assert request.max_tokens == 64
        assert "上海天气" in request.prompt
        return SamplingResult(text="晴，25 度", model="fake-llm")

    transport = FakeServerTransport(capabilities={"tools": {}, "sampling": {}})
    async with client(transport, sampler=sampler):
        await transport.push(
            "sampling/createMessage",
            {
                "messages": [{"role": "user", "content": {"type": "text", "text": "上海天气"}}],
                "maxTokens": 64,
                "systemPrompt": "简洁回答",
            },
        )
        reply = await wait_for(
            lambda: next(
                (
                    item
                    for item in transport.requests
                    if item.get("method") is None and item.get("id") == "srv-1"
                ),
                None,
            )
        )

    assert reply["result"]["role"] == "assistant"
    assert reply["result"]["content"] == {"type": "text", "text": "晴，25 度"}
    assert reply["result"]["model"] == "fake-llm"


async def test_sampling_without_sampler_replies_method_not_found() -> None:
    """没提供 sampler：明确回 -32601，服务端据此不做反向调用。"""
    transport = FakeServerTransport(capabilities={"tools": {}})
    async with client(transport):
        await transport.push(
            "sampling/createMessage",
            {"messages": [], "maxTokens": 8},
        )
        reply = await wait_for(
            lambda: next(
                (
                    item
                    for item in transport.requests
                    if item.get("method") is None and item.get("id") == "srv-1"
                ),
                None,
            )
        )

    assert reply["error"]["code"] == -32601


async def test_sampling_capability_is_declared_only_with_sampler() -> None:
    """握手时声明：有 sampler 才写 sampling 能力。"""
    without = FakeServerTransport(capabilities={"tools": {}})
    async with client(without) as c:
        assert "tools" in c.capabilities  # 服务端声明的能力被记下来了
    init = without.method_calls("initialize")[0]
    assert init["params"]["capabilities"] == {}

    async def sampler(request: SamplingRequest) -> SamplingResult:  # pragma: no cover
        return SamplingResult(text="x")

    with_sampler = FakeServerTransport(capabilities={"tools": {}})
    async with client(with_sampler, sampler=sampler):
        pass
    init = with_sampler.method_calls("initialize")[0]
    assert init["params"]["capabilities"] == {"sampling": {}}


async def test_sampling_failure_replies_error_instead_of_hanging() -> None:
    """采样抛错：回 error。沉默会让服务端一直等到超时。"""

    async def broken(request: SamplingRequest) -> SamplingResult:
        raise RuntimeError("模型挂了")

    transport = FakeServerTransport(capabilities={"tools": {}})
    async with client(transport, sampler=broken):
        await transport.push("sampling/createMessage", {"messages": [], "maxTokens": 8})
        reply = await wait_for(
            lambda: next(
                (
                    item
                    for item in transport.requests
                    if item.get("method") is None and item.get("id") == "srv-1"
                ),
                None,
            )
        )

    assert reply["error"]["code"] == -32603
    assert "模型挂了" in reply["error"]["message"]


async def test_sampler_may_return_plain_text() -> None:
    """允许直接回一句话，省掉包装（宿主写起来更省事）。"""

    async def sampler(request: SamplingRequest) -> str:
        return "直接一句"

    transport = FakeServerTransport(capabilities={"tools": {}})
    async with client(transport, sampler=sampler):
        await transport.push("sampling/createMessage", {"messages": [], "maxTokens": 8})
        reply = await wait_for(
            lambda: next(
                (
                    item
                    for item in transport.requests
                    if item.get("method") is None and item.get("id") == "srv-1"
                ),
                None,
            )
        )

    assert reply["result"]["content"]["text"] == "直接一句"
