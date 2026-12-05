"""MCP 测试。逐条对应规格 §8 的 35 项。

三种传输都测：stdio 用内存管道、Streamable 与旧版 SSE 直接调路由 handler。
不启真实网络——那是 demo 冒烟的事，这里要的是「协议行为对不对」。
"""

from __future__ import annotations

import json
from typing import Any, AsyncIterator, Mapping

import pytest

from apexpilot.adapters.http import Request, Response, Router
from apexpilot.agentkit.tool import ToolSpec, register_tools, tool
from apexpilot.gateway.mcp import (
    LATEST_PROTOCOL_VERSION,
    PROTOCOL_VERSIONS,
    MCPServer,
    mount_sse,
    mount_streamable,
    serve_stdio,
)
from apexpilot.kernel import (
    McpExposure,
    ModuleManifest,
    ModuleRegistry,
    Principal,
    ToolRegistry,
)

# ---------------------------------------------------------------- 工具与模块


@tool(id="module:demo.echo", description="原样回显")
def echo(text: str) -> dict[str, Any]:
    """回显。"""
    return {"echo": text}


@tool(id="module:demo.boom", description="总是失败")
def boom() -> dict[str, Any]:
    """炸。"""
    raise RuntimeError("工具内部炸了")


@tool(id="module:secret.hidden", description="不该暴露")
def hidden() -> str:
    """秘密。"""
    return "secret"


DEMO_MANIFEST = ModuleManifest(
    id="demo", version="0.1.0", abi="1.0", mcp=McpExposure(tools=("echo", "boom"))
)
#: 没声明 mcp —— 默认不暴露
SECRET_MANIFEST = ModuleManifest(id="secret", version="0.1.0", abi="1.0")


def build_server(*, policy: Any = None) -> MCPServer:
    modules = ModuleRegistry()
    modules.register(DEMO_MANIFEST)
    modules.register(SECRET_MANIFEST)
    registry = ToolRegistry("test")
    specs: tuple[ToolSpec, ...] = (echo, boom, hidden)
    register_tools(registry, specs)
    return MCPServer(specs=specs, modules=modules, registry=registry, policy=policy)


def rpc(
    method: str, params: Mapping[str, Any] | None = None, *, id: Any = 1
) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if id is not None:
        message["id"] = id
    if params is not None:
        message["params"] = dict(params)
    return message


async def call(server: MCPServer, message: Mapping[str, Any]) -> dict[str, Any]:
    payload = await server.handle(message)
    assert payload is not None
    return payload


def request(method: str, path: str, **kwargs: Any) -> Request:
    return Request(method, path, **kwargs)


# ---------------------------------------------------------------- 生命周期


async def test_initialize_returns_version_and_capabilities() -> None:
    """#1"""
    server = build_server()
    result = await call(
        server, rpc("initialize", {"protocolVersion": LATEST_PROTOCOL_VERSION})
    )
    body = result["result"]
    assert body["protocolVersion"] in PROTOCOL_VERSIONS
    assert body["capabilities"]["tools"]["listChanged"] is False
    assert body["serverInfo"]["name"] == "apexpilot"


async def test_initialize_honours_old_version() -> None:
    """#2：客户端要旧版就给旧版（它可能只认那个）。"""
    server = build_server()
    result = await call(server, rpc("initialize", {"protocolVersion": "2024-11-05"}))
    assert result["result"]["protocolVersion"] == "2024-11-05"


async def test_initialize_unknown_version_falls_back() -> None:
    """#3：不认识的版本回服务端最新。"""
    server = build_server()
    result = await call(server, rpc("initialize", {"protocolVersion": "1999-01-01"}))
    assert result["result"]["protocolVersion"] == LATEST_PROTOCOL_VERSION


async def test_notification_returns_none() -> None:
    """#13：notification 不回包。"""
    server = build_server()
    assert await server.handle(rpc("notifications/initialized", id=None)) is None
    assert server.initialized is True


async def test_ping() -> None:
    """#14"""
    server = build_server()
    result = await call(server, rpc("ping"))
    assert result["result"] == {}


# ---------------------------------------------------------------- 暴露面


async def test_tools_list_only_whitelisted() -> None:
    """#4：集合等于 manifest 并集。"""
    server = build_server()
    result = await call(server, rpc("tools/list"))
    names = {entry["name"] for entry in result["result"]["tools"]}
    assert names == {"module_demo__echo", "module_demo__boom"}


async def test_undeclared_module_not_exposed() -> None:
    """#5：没声明 mcp 的模块不出现。"""
    server = build_server()
    assert "module_secret__hidden" not in server.exposed_tools


async def test_tool_names_are_flat() -> None:
    """#6：对外名字不含 : 与 .（很多客户端会拒绝）。"""
    server = build_server()
    for name in server.exposed_tools:
        assert ":" not in name and "." not in name


async def test_tool_without_description_still_valid() -> None:
    """#7：没描述也要是合法响应，不报错。"""

    @tool(id="module:demo.nodesc")
    def nodesc(x: int) -> int:
        return x

    modules = ModuleRegistry()
    modules.register(
        ModuleManifest(
            id="demo", version="0.1.0", abi="1.0", mcp=McpExposure(tools=("nodesc",))
        )
    )
    registry = ToolRegistry("t")
    register_tools(registry, (nodesc,))
    server = MCPServer(specs=(nodesc,), modules=modules, registry=registry)

    result = await call(server, rpc("tools/list"))
    entry = result["result"]["tools"][0]
    assert entry["name"] == "module_demo__nodesc"
    assert isinstance(entry["description"], str)


async def test_manifest_mcp_defaults_to_none() -> None:
    """#34：不写 mcp 就是不暴露。"""
    assert SECRET_MANIFEST.mcp is None
    assert ModuleManifest(id="x", version="1", abi="1.0").mcp is None


# ---------------------------------------------------------------- 工具调用


async def test_tools_call_success() -> None:
    """#8"""
    server = build_server()
    result = await call(
        server,
        rpc("tools/call", {"name": "module_demo__echo", "arguments": {"text": "hi"}}),
    )
    body = result["result"]
    assert body["content"][0]["type"] == "text"
    assert json.loads(body["content"][0]["text"]) == {"echo": "hi"}
    assert body.get("isError") is not True


async def test_tools_call_unknown_tool() -> None:
    """#9：未知工具是 JSON-RPC error，不是 isError。"""
    server = build_server()
    result = await call(server, rpc("tools/call", {"name": "nope"}))
    assert result["error"]["code"] == -32602
    assert "nope" in result["error"]["message"]


async def test_tools_call_bad_arguments() -> None:
    """#10：参数类型不对 → -32602。"""
    server = build_server()
    result = await call(
        server, rpc("tools/call", {"name": "module_demo__echo", "arguments": [1, 2]})
    )
    assert result["error"]["code"] == -32602


async def test_tool_exception_becomes_is_error() -> None:
    """#11：工具内部抛异常 → isError=true，不是 JSON-RPC error。"""
    server = build_server()
    result = await call(
        server, rpc("tools/call", {"name": "module_demo__boom", "arguments": {}})
    )
    assert "error" not in result, "工具失败不该走 JSON-RPC 错误通道"
    assert result["result"]["isError"] is True
    assert "炸" in result["result"]["content"][0]["text"]


async def test_tools_call_by_raw_id() -> None:
    """扁平名是标准路径，原始 id 也接受（手工调试不必先查映射）。"""
    server = build_server()
    result = await call(
        server, rpc("tools/call", {"name": "module:demo.echo", "arguments": {"text": "x"}})
    )
    assert result["result"]["isError"] is False


async def test_unknown_method() -> None:
    """#12"""
    server = build_server()
    result = await call(server, rpc("tools/nope"))
    assert result["error"]["code"] == -32601


# ---------------------------------------------------------------- 协议层错误


async def test_invalid_json() -> None:
    """#15"""
    from apexpilot.gateway.mcp import parse_message

    with pytest.raises(Exception) as excinfo:
        parse_message(b"{not json}")
    assert getattr(excinfo.value, "code", None) == -32700


async def test_missing_jsonrpc_field() -> None:
    """#16"""
    from apexpilot.gateway.mcp import JsonRpcError, parse_message

    with pytest.raises(JsonRpcError) as excinfo:
        parse_message(b'{"method": "ping", "id": 1}')
    assert excinfo.value.code == -32600


async def test_batch_rejected() -> None:
    from apexpilot.gateway.mcp import JsonRpcError, parse_message

    with pytest.raises(JsonRpcError) as excinfo:
        parse_message(b'[{"jsonrpc": "2.0", "method": "ping", "id": 1}]')
    assert excinfo.value.code == -32600


# ---------------------------------------------------------------- stdio 传输


class _Pipe:
    """把预置的行当 stdin，把写出的内容收进列表。"""

    def __init__(self, lines: list[str]) -> None:
        self._lines = list(lines)

    def readline(self) -> str:
        return self._lines.pop(0) if self._lines else ""


class _Sink:
    def __init__(self) -> None:
        self.written: list[str] = []

    def write(self, text: str) -> None:
        self.written.append(text)

    def flush(self) -> None:
        pass


def test_stdio_roundtrip() -> None:
    """#17：写一行读一行。"""
    server = build_server()
    message = rpc("initialize", {"protocolVersion": LATEST_PROTOCOL_VERSION})
    stdin = _Pipe([json.dumps(message) + "\n"])
    stdout = _Sink()
    count = serve_stdio(server, stdin=stdin, stdout=stdout, stderr=_Sink())
    assert count == 1
    payload = json.loads(stdout.written[0])
    assert payload["result"]["protocolVersion"] == LATEST_PROTOCOL_VERSION


def test_stdio_stdout_only_protocol() -> None:
    """#18：stdout 只有 JSON 行，没有日志。"""
    server = build_server()
    stdin = _Pipe(
        [
            json.dumps(rpc("initialize")) + "\n",
            "\n",  # 空行
            json.dumps(rpc("tools/list", id=2)) + "\n",
        ]
    )
    stdout = _Sink()
    logs = _Sink()
    serve_stdio(server, stdin=stdin, stdout=stdout, stderr=logs)

    assert len(stdout.written) == 2
    for line in stdout.written:
        assert line.endswith("\n")
        json.loads(line)  # 每一行都必须是完整 JSON
        assert "\n" not in line[:-1], "协议行不能含内嵌换行"
    assert any("[mcp]" in line for line in logs.written), "日志应走 stderr"


def test_stdio_invalid_line_gets_error_response() -> None:
    """坏 JSON 也回一条错误包，而不是让连接静默断掉。"""
    server = build_server()
    stdout = _Sink()
    serve_stdio(server, stdin=_Pipe(["{broken\n"]), stdout=stdout, stderr=_Sink())
    payload = json.loads(stdout.written[0])
    assert payload["error"]["code"] == -32700
    assert payload["id"] is None


# ------------------------------------------------------- Streamable HTTP 传输


def _streamable_router(server: MCPServer) -> Router:
    router = Router()
    mount_streamable(router, server)
    return router


def _accept() -> Mapping[str, str]:
    return {"accept": "application/json, text/event-stream"}


async def test_streamable_post_request() -> None:
    """#20"""
    router = _streamable_router(build_server())
    route, _, _ = router.match("POST", "/mcp")
    assert route is not None
    response = await route.handler(
        request("POST", "/mcp", body=json.dumps(rpc("ping")).encode(), headers=_accept())
    )
    assert isinstance(response, Response)
    assert response.status == 200
    assert "application/json" in response.headers["content-type"]
    assert json.loads(response.body)["result"] == {}


async def test_streamable_post_notification() -> None:
    """#21：notification 回 202 空体。"""
    router = _streamable_router(build_server())
    route, _, _ = router.match("POST", "/mcp")
    body = json.dumps(rpc("notifications/initialized", id=None)).encode()
    response = await route.handler(
        request("POST", "/mcp", body=body, headers=_accept())
    )
    assert response.status == 202
    assert response.body == b""


async def test_streamable_accept_required() -> None:
    """#22：Accept 缺 event-stream → 406。"""
    router = _streamable_router(build_server())
    route, _, _ = router.match("POST", "/mcp")
    response = await route.handler(
        request(
            "POST",
            "/mcp",
            body=json.dumps(rpc("ping")).encode(),
            headers={"accept": "application/json"},
        )
    )
    assert response.status == 406


async def test_streamable_bad_protocol_version() -> None:
    """#23"""
    router = _streamable_router(build_server())
    route, _, _ = router.match("POST", "/mcp")
    headers = dict(_accept())
    headers["mcp-protocol-version"] = "2099-01-01"
    response = await route.handler(
        request("POST", "/mcp", body=json.dumps(rpc("ping")).encode(), headers=headers)
    )
    assert response.status == 400


async def test_streamable_missing_version_header_ok() -> None:
    """#24：不带版本头按 2025-03-26 假定，正常处理。"""
    router = _streamable_router(build_server())
    route, _, _ = router.match("POST", "/mcp")
    response = await route.handler(
        request("POST", "/mcp", body=json.dumps(rpc("ping")).encode(), headers=_accept())
    )
    assert response.status == 200


async def test_streamable_get_is_405() -> None:
    """#25"""
    router = _streamable_router(build_server())
    route, _, _ = router.match("GET", "/mcp")
    assert route is not None
    response = await route.handler(request("GET", "/mcp"))
    assert response.status == 405
    assert response.headers["allow"] == "POST"


async def test_streamable_origin_rejected() -> None:
    """#26：恶意 Origin → 403（防 DNS rebinding）。"""
    router = _streamable_router(build_server())
    route, _, _ = router.match("POST", "/mcp")
    headers = dict(_accept())
    headers["origin"] = "https://evil.example.com"
    response = await route.handler(
        request("POST", "/mcp", body=json.dumps(rpc("ping")).encode(), headers=headers)
    )
    assert response.status == 403


async def test_streamable_local_origin_allowed() -> None:
    """#27"""
    router = _streamable_router(build_server())
    route, _, _ = router.match("POST", "/mcp")
    headers = dict(_accept())
    headers["origin"] = "http://localhost:3000"
    response = await route.handler(
        request("POST", "/mcp", body=json.dumps(rpc("ping")).encode(), headers=headers)
    )
    assert response.status == 200


async def test_streamable_no_origin_allowed() -> None:
    """非浏览器客户端不带 Origin，不该被拦。"""
    router = _streamable_router(build_server())
    route, _, _ = router.match("POST", "/mcp")
    response = await route.handler(
        request("POST", "/mcp", body=json.dumps(rpc("ping")).encode(), headers=_accept())
    )
    assert response.status == 200


# ------------------------------------------------------------ HTTP+SSE 传输


def _sse_router(server: MCPServer) -> Router:
    router = Router()
    mount_sse(router, server)
    return router


async def test_sse_first_event_is_endpoint() -> None:
    """#29：第一个 event 必须是 endpoint。"""
    router = _sse_router(build_server())
    route, _, _ = router.match("GET", "/sse")
    response = await route.handler(request("GET", "/sse", headers=_accept()))
    assert response.stream is not None
    stream: AsyncIterator[bytes] = response.stream
    try:
        first = await stream.__anext__()
        text = first.decode()
        assert text.startswith("event: endpoint")
        assert "/messages?sessionId=" in text
    finally:
        await stream.aclose()  # type: ignore[attr-defined]


async def test_sse_post_returns_202_and_response_flows_through_stream() -> None:
    """#30 / #31：POST 回 202，真正的响应从流里来。"""
    router = _sse_router(build_server())
    sse_route, _, _ = router.match("GET", "/sse")
    post_route, _, _ = router.match("POST", "/messages")

    sse_response = await sse_route.handler(request("GET", "/sse", headers=_accept()))
    stream: AsyncIterator[bytes] = sse_response.stream  # type: ignore[assignment]
    try:
        first = (await stream.__anext__()).decode()
        session_id = first.split("sessionId=")[1].strip()
        assert session_id

        post_response = await post_route.handler(
            request(
                "POST",
                "/messages",
                body=json.dumps(rpc("ping", id=7)).encode(),
                query={"sessionId": session_id},
                headers=_accept(),
            )
        )
        assert post_response.status == 202
        assert post_response.body == b""

        event = (await stream.__anext__()).decode()
        assert event.startswith("event: message")
        payload = json.loads(event.split("data: ", 1)[1].strip())
        assert payload["id"] == 7
        assert payload["result"] == {}
    finally:
        await stream.aclose()  # type: ignore[attr-defined]


async def test_sse_unknown_session_is_404() -> None:
    """#32"""
    router = _sse_router(build_server())
    route, _, _ = router.match("POST", "/messages")
    response = await route.handler(
        request(
            "POST",
            "/messages",
            body=json.dumps(rpc("ping")).encode(),
            query={"sessionId": "nope"},
        )
    )
    assert response.status == 404


# ---------------------------------------------------------------- 授权


async def test_policy_denial_is_tool_error() -> None:
    """#33：策略拒绝用 isError，不是 JSON-RPC error。"""
    from apexpilot.kernel import PolicyEngine
    from apexpilot.kernel.policy_rules import DenyAll

    engine = PolicyEngine("t")
    engine.add_rule(DenyAll())
    server = build_server(policy=engine)

    result = await call(
        server,
        rpc("tools/call", {"name": "module_demo__echo", "arguments": {"text": "x"}}),
    )
    assert "error" not in result
    assert result["result"]["isError"] is True
    assert "策略拒绝" in result["result"]["content"][0]["text"]


async def test_policy_allow_passes_principal() -> None:
    """装配 policy 时 handle 接受 principal；匿名主体被 DenyAnonymous 拦。"""
    from apexpilot.kernel import PolicyEngine
    from apexpilot.kernel.policy_rules import DenyAnonymous

    engine = PolicyEngine("t")
    engine.add_rule(DenyAnonymous())
    server = build_server(policy=engine)

    anonymous = await call(
        server,
        rpc("tools/call", {"name": "module_demo__echo", "arguments": {"text": "x"}}),
    )
    assert anonymous["result"]["isError"] is True

    authenticated = await server.handle(
        rpc("tools/call", {"name": "module_demo__echo", "arguments": {"text": "x"}}),
        principal=Principal("alice"),
    )
    assert authenticated is not None
    assert authenticated["result"]["isError"] is False


# ---------------------------------------------------------------- ABI 台账


async def test_three_abi_minor_tracked_together() -> None:
    """#35：R4/R6/R9 三条 ABI minor 在台账里必须同批。"""
    from pathlib import Path

    ledger = (
        Path(__file__).resolve().parent.parent.parent
        / "docs"
        / "实施"
        / "裁决-Q10-Q14.md"
    )
    text = ledger.read_text(encoding="utf-8")
    assert "R4" in text and "R6" in text and "R9" in text
    assert "同批" in text or "同一次发版" in text
