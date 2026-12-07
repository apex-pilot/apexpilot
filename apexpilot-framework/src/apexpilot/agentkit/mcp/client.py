"""MCP 客户端：握手、按 id 关联响应、取工具、调工具。

**id 关联放在这里而不是传输层**，因为三种传输的消息流向不一样（见 ``transport.py``）：
只有把「发出去的请求」和「收回来的消息」解耦，stdio / Streamable HTTP / 旧版 SSE
才能共用一个客户端。

Q-27 补上的四件事：

- ``resources/list`` / ``resources/read``：server 暴露的文件与片段（知识不在我们手里时，
  这是唯一的入口）；
- ``prompts/list`` / ``prompts/get``：server 侧的模板，宿主要用就得能取到；
- ``sampling/createMessage``：**server → client 的请求**，我们用自己的模型替它采样。
  不提供 sampler 时明确回 ``MethodNotFound``（服务端据此不做反向调用），不假装处理；
- 工具快照 + ``refresh()``：``tools/list`` 每次翻页取全，但结果缓存住；运行期每轮重取
  会让「模型看到的工具集」随会话漂移，属最难查的那类问题。服务端发
  ``notifications/tools/list_changed`` 时自动失效。

``roots`` 仍不做：它是「告诉对方我这边的目录边界」，属宿主文件系统的策略，SDK 没有立场。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Optional, Sequence, Tuple

from .errors import (
    MCPConnectionError,
    MCPError,
    MCPProtocolError,
    MCPTimeoutError,
    MCPToolError,
    _text_of,
)
from .transport import Transport

__all__ = (
    "MCPClient",
    "Sampler",
    "SamplingRequest",
    "SamplingResult",
)

_log = logging.getLogger("apexpilot.agentkit.mcp")


@dataclass(frozen=True)
class SamplingRequest:
    """服务端发来的采样请求（``sampling/createMessage``）。

    ``messages`` 保留原始形状：MCP 的采样消息结构与我们的 :class:`Message` 不一样
    （它用 ``role`` + ``content`` 平铺），强行转换会在往返中丢东西。
    """

    messages: Tuple[Mapping[str, Any], ...]
    max_tokens: int = 512
    system_prompt: str = ""
    model_preferences: Mapping[str, Any] = field(default_factory=dict)
    raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def prompt(self) -> str:
        """把 messages 摊平成一段文本，方便直接喂给模型。

        多模态内容（image/audio）只取 ``text`` 字段，缺失时写占位——宁可让模型知道
        「这里有个它看不见的东西」，也不要静默丢掉一整轮上下文。
        """
        lines = []
        if self.system_prompt:
            lines.append(f"system: {self.system_prompt}")
        for message in self.messages:
            role = message.get("role") or "user"
            content = message.get("content")
            if isinstance(content, Mapping):
                text = content.get("text") or content.get("type") or ""
            elif isinstance(content, str):
                text = content
            else:
                text = ""
            lines.append(f"{role}: {text}")
        return "\n".join(lines)


@dataclass(frozen=True)
class SamplingResult:
    """采样结果。``to_dict`` 就是 MCP 期望的 ``result`` 形状。"""

    text: str
    model: str = "apexpilot"
    stop_reason: str = "endTurn"

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": "assistant",
            "content": {"type": "text", "text": self.text},
            "model": self.model,
            "stopReason": self.stop_reason,
        }


#: 采样回调：拿到请求，返回结果（或用 :class:`SamplingResult` 包一层）。
Sampler = Callable[[SamplingRequest], Awaitable[SamplingResult]]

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
        "_sampler",
        "_server_info",
        "_tasks",
        "_timeout",
        "_tools",
        "_transport",
    )

    def __init__(
        self,
        transport: Transport,
        *,
        name: str = "mcp",
        timeout: float = 30.0,
        protocol_version: str = DEFAULT_PROTOCOL_VERSION,
        sampler: Optional[Sampler] = None,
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
        # 不传 sampler 就不声明 sampling 能力：声明了却答不上来，服务端会一直等到超时
        self._sampler = sampler
        self._tasks: set[asyncio.Task[None]] = set()
        self._tools: Optional[Tuple[dict[str, Any], ...]] = None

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
                # 客户端能力：只有真的能采样时才声明 sampling，否则服务端会反向调用并等到超时
                "capabilities": {"sampling": {}} if self._sampler is not None else {},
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

    async def list_tools(self, *, refresh: bool = False) -> tuple[dict[str, Any], ...]:
        """取全部工具（自动跟 ``nextCursor`` 翻页），结果**缓存**。

        为什么要缓存：运行期每轮重取会让「模型看到的工具集」随会话漂移——同一个对话
        里前一轮有 12 个工具、后一轮 13 个，模型的行为就变了，而日志里看不出原因。
        需要新工具时显式 :meth:`refresh`，或让服务端发 ``notifications/tools/list_changed``。
        """
        if self._tools is not None and not refresh:
            return self._tools
        tools = tuple(
            item for item in await self._paginate("tools/list", "tools") if item.get("name")
        )
        self._tools = tools
        return tools

    def refresh(self) -> None:
        """清掉工具快照：下一次 ``list_tools`` 会重新翻页取全。

        同步方法：它只清一个字段，不该让调用方为一个无 IO 的动作 await。
        """
        self._tools = None

    # ------------------------------------------------------------------ resources / prompts
    async def list_resources(self) -> tuple[dict[str, Any], ...]:
        """取全部资源（``resources/list``，自动翻页）。"""
        self._require("resources", "resources/list")
        return await self._paginate("resources/list", "resources")

    async def read_resource(self, uri: str) -> tuple[dict[str, Any], ...]:
        """读一个资源，返回 ``contents``（可能多条：一个 uri 下若干片段）。

        空 ``contents`` 不兜底成空字符串：调用方需要知道"这个资源是空的"与
        "读失败了"的区别，前者是数据问题，后者该重试。
        """
        if not uri or not str(uri).strip():
            raise MCPProtocolError(-32602, "read_resource 的 uri 不能为空", method="resources/read")
        self._require("resources", "resources/read")
        result = await self.request("resources/read", {"uri": str(uri)})
        contents = result.get("contents")
        if not isinstance(contents, Sequence):
            raise MCPProtocolError(
                -32603,
                f"resources/read 的 contents 应为数组，当前为 {type(contents).__name__}",
                method="resources/read",
            )
        return tuple(dict(item) for item in contents if isinstance(item, Mapping))

    async def list_prompts(self) -> tuple[dict[str, Any], ...]:
        """取全部提示词模板（``prompts/list``，自动翻页）。"""
        self._require("prompts", "prompts/list")
        return await self._paginate("prompts/list", "prompts")

    async def get_prompt(
        self, name: str, arguments: Optional[Mapping[str, Any]] = None
    ) -> dict[str, Any]:
        """取一个模板并**带上服务端渲染好的消息**（``prompts/get``）。

        渲染在服务端做：模板里的变量补全、多语言、版本都归它管，客户端不该猜。
        """
        if not name or not str(name).strip():
            raise MCPProtocolError(-32602, "get_prompt 的 name 不能为空", method="prompts/get")
        self._require("prompts", "prompts/get")
        params: dict[str, Any] = {"name": str(name)}
        if arguments:
            params["arguments"] = dict(arguments)
        return await self.request("prompts/get", params)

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
    async def _paginate(
        self,
        method: str,
        key: str,
        extra: Optional[Mapping[str, Any]] = None,
    ) -> tuple[dict[str, Any], ...]:
        """按 ``nextCursor`` 翻页取全。

        游标回环直接报错：服务端若一直回同一个 cursor，这里会无限请求——那是线上最糟的
        一种挂法（不报错、不停、烧额度）。
        """
        items: list[dict[str, Any]] = []
        cursor: Optional[str] = None
        seen: set[str] = set()
        while True:
            params: dict[str, Any] = dict(extra or {})
            if cursor:
                params["cursor"] = cursor
            result = await self.request(method, params)
            for item in result.get(key) or ():
                if isinstance(item, Mapping):
                    items.append(dict(item))
            cursor = result.get("nextCursor")
            if not cursor:
                return tuple(items)
            if cursor in seen:
                raise MCPProtocolError(
                    -32603,
                    f"{method} 的 nextCursor 出现回环（{cursor!r}）：拒绝无限翻页",
                    method=method,
                )
            seen.add(cursor)

    def _require(self, capability: str, method: str) -> None:
        """本地先拒：能力没声明时不必发一次注定失败的请求。

        也避免"服务端回了空列表"被误读成"它没有资源"——真实原因是它压根没这能力。
        """
        if capability not in self._capabilities:
            raise MCPProtocolError(
                -32601,
                f"MCP server {self._name!r} 没有声明 {capability} 能力"
                f"（capabilities={sorted(self._capabilities)}）",
                method=method,
            )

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
        """一条进来的 MCP 消息，按「请求 / 通知 / 响应」三分类路由。

        分类依据是 **有没有 method**，不是有没有 id：服务端发来的请求也带 id
        （由它自己分配），早先按 ``id is None`` 判断，会把 sampling 请求当成
        "不认识的响应 id" 直接丢掉——服务端就一直等到超时。
        """
        method = message.get("method")
        request_id = message.get("id")

        if method is not None and request_id is not None:
            # 服务端 → 客户端的请求：sampling 走这里
            self._spawn(
                self._serve_server_request(request_id, str(method), message.get("params") or {})
            )
            return
        if method is not None:
            self._on_notification(str(method))
            return
        if request_id is None:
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

    def _spawn(self, coro: Any) -> None:
        """起一个后台任务并**持有引用**：不持有时任务可能在跑完前被 GC 掉。"""
        loop = asyncio.get_running_loop()
        task = loop.create_task(coro)
        self._tasks.add(task)

        def _done(finished: asyncio.Task[None]) -> None:
            self._tasks.discard(finished)
            if finished.cancelled():
                return
            error = finished.exception()
            if error is not None:  # pragma: no cover - 兜底，正常路径不会到
                _log.warning("处理服务端请求失败：%s: %s", type(error).__name__, error)

        task.add_done_callback(_done)

    async def _serve_server_request(
        self, request_id: Any, method: str, params: Mapping[str, Any]
    ) -> None:
        """回一个服务端发来的请求。答不上来也必须回 error——沉默等于让对方等到超时。"""
        if method != "sampling/createMessage" or self._sampler is None:
            await self._send_reply({**_method_not_found(method), "id": request_id})
            return
        try:
            request = SamplingRequest(
                messages=tuple(
                    item for item in (params.get("messages") or ()) if isinstance(item, Mapping)
                ),
                max_tokens=int(params.get("maxTokens") or 512),
                system_prompt=str(params.get("systemPrompt") or ""),
                model_preferences=dict(params.get("modelPreferences") or {}),
                raw=dict(params),
            )
            outcome = await self._sampler(request)
            if isinstance(outcome, str):
                # 允许宿主直接返回一句话，省掉包装
                outcome = SamplingResult(text=outcome)
            reply: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": outcome.to_dict(),
            }
        except Exception as exc:  # noqa: BLE001 - 采样失败要回给对端，不能静默
            reply = {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {
                    "code": -32603,
                    "message": f"采样失败：{type(exc).__name__}: {exc}",
                },
            }
        await self._send_reply(reply)

    async def _send_reply(self, reply: Mapping[str, Any]) -> None:
        """把回复写回传输层。连接已断时静默（对方已经走了，抛异常只会污染读取循环）。"""
        try:
            await self._transport.send(reply)
        except Exception as exc:  # noqa: BLE001
            _log.debug("回包失败（连接可能已断）：%s: %s", type(exc).__name__, exc)

    def _on_notification(self, method: str) -> None:
        """服务端通知。目前只认「工具列表变了」——它直接决定快照要不要失效。"""
        if method == "notifications/tools/list_changed":
            self._tools = None
            _log.debug("MCP server %s 通知工具列表变化，已清空工具快照", self._name)
            return
        _log.debug("MCP server %s 发来通知：%s", self._name, method)

    def _fail_all(self, exc: BaseException) -> None:
        pending, self._pending = self._pending, {}
        for future in pending.values():
            if not future.done():
                future.set_exception(exc)
