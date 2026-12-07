"""MCP 客户端：握手、按 id 关联响应、取工具、调工具。

**id 关联放在这里而不是传输层**，因为三种传输的消息流向不一样（见 ``transport.py``）：
只有把「发出去的请求」和「收回来的消息」解耦，stdio / Streamable HTTP / 旧版 SSE
才能共用一个客户端。

明确不做（收到就回 ``MethodNotFound``，不假装处理）：

- ``resources`` / ``prompts`` / ``roots``：Agent 用不上，做了是负担；
- **server → client 的请求**（``sampling`` 会用到）：我们是纯消费方，不提供模型给 server 反向调。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Mapping, Optional

from .errors import (
    MCPConnectionError,
    MCPError,
    MCPProtocolError,
    MCPTimeoutError,
    MCPToolError,
    _text_of,
)
from .transport import Transport

__all__ = ("MCPClient",)

_log = logging.getLogger("apexpilot.agentkit.mcp")

#: 客户端声明的协议版本。服务端不认时以它返回的为准（MCP 要求客户端接受降级）。
DEFAULT_PROTOCOL_VERSION = "2024-11-05"


def _method_not_found(method: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "error": {"code": -32601, "message": f"客户端不处理 {method}"}}


class MCPClient:
    """一条 MCP 会话。

    生命周期归属于**宿主**（应用启动时建、进程退出时关），不是每次 Agent 调用建一个：
    stdio 传输背后是一个长驻子进程，每次新建等于每轮重启一个进程。
    """

    __slots__ = (
        "_capabilities",
        "_closed",
        "_name",
        "_next_id",
        "_pending",
        "_protocol_version",
        "_reader",
        "_server_info",
        "_timeout",
        "_transport",
    )

    def __init__(
        self,
        transport: Transport,
        *,
        name: str = "mcp",
        timeout: float = 30.0,
        protocol_version: str = DEFAULT_PROTOCOL_VERSION,
    ) -> None:
        if not name or not str(name).strip():
            raise ValueError("name 不能为空：它同时是工具 id 的命名空间（mcp:<name>.<tool>）")
        if timeout <= 0:
            raise ValueError(f"timeout 必须为正数，当前为 {timeout}")
        self._transport = transport
        self._name = str(name).strip()
        self._timeout = float(timeout)
        self._protocol_version = protocol_version
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._reader: Optional[asyncio.Task[None]] = None
        self._closed = False
        self._server_info: Mapping[str, Any] = {}
        self._capabilities: Mapping[str, Any] = {}

    # ------------------------------------------------------------------ 属性
    @property
    def name(self) -> str:
        return self._name

    @property
    def server_info(self) -> Mapping[str, Any]:
        """``initialize`` 返回的 ``serverInfo``。"""
        return self._server_info

    @property
    def capabilities(self) -> Mapping[str, Any]:
        """``initialize`` 返回的 ``capabilities``。"""
        return self._capabilities

    @property
    def protocol_version(self) -> str:
        """实际协商定的版本（以服务端返回为准）。"""
        return self._protocol_version

    # ------------------------------------------------------------------ 生命周期
    async def __aenter__(self) -> "MCPClient":
        await self.start()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.close()

    async def start(self) -> None:
        """启动传输 + 握手。握手失败会关掉传输，不留半开连接。"""
        if self._reader is not None:
            return
        self._closed = False
        await self._transport.start()
        self._reader = asyncio.create_task(self._read_loop(), name=f"mcp-reader:{self._name}")
        try:
            await self._handshake()
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        self._closed = True
        self._fail_all(MCPConnectionError(f"MCP 会话 {self._name} 已关闭"))
        if self._reader is not None:
            self._reader.cancel()
            try:
                await self._reader
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 - 关闭路径不抛
                pass
            self._reader = None
        await self._transport.close()

    # ------------------------------------------------------------------ 协议
    async def _handshake(self) -> None:
        result = await self.request(
            "initialize",
            {
                "protocolVersion": self._protocol_version,
                # 客户端能力：空对象 = 不提供 sampling / roots，服务端不应反向请求我们
                "capabilities": {},
                "clientInfo": {"name": "apexpilot", "version": "1"},
            },
        )
        self._server_info = result.get("serverInfo") or {}
        self._capabilities = result.get("capabilities") or {}
        # 服务端可能降级到它支持的版本，以它为准
        negotiated = result.get("protocolVersion")
        if isinstance(negotiated, str) and negotiated:
            self._protocol_version = negotiated
        if "tools" not in self._capabilities:
            raise MCPProtocolError(
                -32601,
                f"MCP server {self._name!r} 不支持 tools"
                f"（capabilities={sorted(self._capabilities)}）",
                method="initialize",
            )
        await self.notify("notifications/initialized")

    async def request(
        self, method: str, params: Optional[Mapping[str, Any]] = None
    ) -> dict[str, Any]:
        """发一个请求并等它的响应。**并发安全**：多个请求同时在飞也能各自拿到结果。"""
        if self._closed:
            raise MCPConnectionError(f"MCP 会话 {self._name} 已关闭")
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        message = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": dict(params or {}),
        }
        try:
            await self._transport.send(message)
        except BaseException:
            self._pending.pop(request_id, None)
            raise
        try:
            result = await asyncio.wait_for(future, timeout=self._timeout)
        except asyncio.TimeoutError:
            self._pending.pop(request_id, None)
            raise MCPTimeoutError(method, self._timeout) from None
        return result

    async def notify(self, method: str, params: Optional[Mapping[str, Any]] = None) -> None:
        """发一个通知（不需要响应）。"""
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = dict(params)
        await self._transport.send(message)

    async def list_tools(self) -> tuple[dict[str, Any], ...]:
        """取全部工具（自动跟 ``nextCursor`` 翻页）。"""
        tools: list[dict[str, Any]] = []
        cursor: Optional[str] = None
        while True:
            params = {"cursor": cursor} if cursor else {}
            result = await self.request("tools/list", params)
            for item in result.get("tools") or ():
                if isinstance(item, Mapping) and item.get("name"):
                    tools.append(dict(item))
            cursor = result.get("nextCursor")
            if not cursor:
                return tuple(tools)

    async def call_tool(self, name: str, arguments: Optional[Mapping[str, Any]] = None) -> str:
        """调一个工具，返回**拼接后的文本**。

        ``isError: true`` 抛 :class:`MCPToolError`——它是工具的业务失败，不是协议错。
        文本以外的内容块（image / resource）被丢弃：不假装支持多模态。
        """
        result = await self.request(
            "tools/call", {"name": name, "arguments": dict(arguments or {})}
        )
        failure = MCPToolError.from_result(name, result)
        if failure is not None:
            raise failure
        return _text_of(result)

    # ------------------------------------------------------------------ 内部
    async def _read_loop(self) -> None:
        try:
            async for message in self._transport.messages():
                self._dispatch(message)
        except asyncio.CancelledError:
            raise
        except MCPError as exc:
            self._fail_all(exc)
        except Exception as exc:  # noqa: BLE001 - 读取线程的任何死法都要让等待方知道
            self._fail_all(MCPConnectionError(f"MCP 读取中断：{type(exc).__name__}: {exc}"))
        else:
            self._fail_all(MCPConnectionError(f"MCP 会话 {self._name} 的连接已结束"))

    def _dispatch(self, message: Mapping[str, Any]) -> None:
        request_id = message.get("id")
        if request_id is None:
            # 服务端 → 客户端的请求（sampling / roots 会用到）：明确拒，不假装处理
            method = message.get("method")
            if method:
                _log.debug("MCP server 发来客户端不处理的请求：%s", method)
                try:
                    asyncio.get_running_loop().create_task(
                        self._transport.send(
                            {**_method_not_found(str(method)), "id": message.get("id")}
                        )
                    )
                except RuntimeError:
                    pass
            return

        future = self._pending.pop(int(request_id), None) if isinstance(request_id, int) else None
        if future is None or future.done():
            return
        error = message.get("error")
        if error:
            future.set_exception(
                MCPProtocolError(
                    int(error.get("code", -32603)),
                    str(error.get("message") or "未知错误"),
                    data=error.get("data"),
                )
            )
            return
        future.set_result(message.get("result") or {})

    def _fail_all(self, exc: BaseException) -> None:
        pending, self._pending = self._pending, {}
        for future in pending.values():
            if not future.done():
                future.set_exception(exc)
