"""MCP 协议核心：生命周期 + 工具分发。

这一层不知道传输怎么走——stdio 也好、HTTP 也好，都是「拿一条消息进来、拿一条
响应出去」。传输层只管搬字节，所以三种传输共用这一份判定逻辑。

**为什么 ``handle`` 是 async**：工具可以是 async 的（``MemoryService.put`` 就要
await 嵌入）。写成 sync 再在传输层 ``asyncio.run``，会让 async 工具的调用路径在
HTTP handler 里炸掉（已有事件循环时不能嵌套 run）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from apexpilot.agentkit.sandbox import Sandbox, SandboxError
from apexpilot.agentkit.tool import ToolSpec
from apexpilot.kernel import Action, ModuleRegistry, PolicyEngine, Principal, ToolRegistry
from apexpilot.kernel.context import flatten_tool_name

from ..jsonrpc import (
    ERROR_INTERNAL,
    ERROR_INVALID_PARAMS,
    ERROR_METHOD_NOT_FOUND,
    JsonRpcError,
    error_response,
    is_notification,
    is_request,
    is_response,
    response,
)

__all__ = ("LATEST_PROTOCOL_VERSION", "PROTOCOL_VERSIONS", "MCPServer")

#: 支持的协议版本，最新的在前。
PROTOCOL_VERSIONS: tuple[str, ...] = ("2025-06-18", "2025-03-26", "2024-11-05")
LATEST_PROTOCOL_VERSION: str = PROTOCOL_VERSIONS[0]


@dataclass(frozen=True)
class _ExposedTool:
    """一个对外暴露的工具：持有 spec（schema 在它身上）与扁平名。"""

    spec: ToolSpec
    flat_name: str


def _to_text(value: Any) -> str:
    """把工具返回值转成 MCP 的 text 内容。

    字符串原样返回（模型读起来最自然）；其余序列化成 JSON——``str(dict)`` 会
    产出单引号伪 JSON，客户端那边解析不了。
    """
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


class MCPServer:
    """把 app 的工具按 manifest 白名单暴露给 MCP 客户端。

    :param specs: app 里**全部** ToolSpec。server 自己按 manifest 过滤——
        从 ``ToolRegistry`` 反查是做不到的：那里只存可调用对象，schema 不在它身上。
    :param modules: 模块注册表，取 ``McpExposure`` 白名单。
    :param registry: 工具注册表，执行时用（也用于校验「声明的工具确实存在」）。
    :param policy: 可选。装配了就按 ``Action(tool_id, "call", ...)`` 判定。
    :param sandbox: 可选。装配了就走它执行工具（隔离边界由实现决定，
        ``capabilities()`` 如实报告实际防住了什么）；不装配则直接 ``spec.ainvoke``。
    """

    __slots__ = (
        "_client_info",
        "_initialized",
        "_instructions",
        "_modules",
        "_policy",
        "_registry",
        "_sandbox",
        "_server_name",
        "_server_version",
        "_specs",
        "_tools",
    )

    def __init__(
        self,
        *,
        specs: Iterable[ToolSpec],
        modules: ModuleRegistry,
        registry: ToolRegistry,
        policy: PolicyEngine | None = None,
        sandbox: Sandbox | None = None,
        server_name: str = "apexpilot",
        server_version: str = "0.1.0",
        instructions: str | None = None,
    ) -> None:
        self._specs: tuple[ToolSpec, ...] = tuple(specs)
        self._modules = modules
        self._registry = registry
        self._policy = policy
        self._sandbox = sandbox
        self._server_name = server_name
        self._server_version = server_version
        self._instructions = instructions
        self._tools: dict[str, _ExposedTool] = {}
        self._initialized = False
        self._client_info: Mapping[str, Any] = {}
        self.refresh()

    # ------------------------------------------------------------- 暴露清单
    def refresh(self) -> int:
        """重算对外工具清单，返回工具数。

        只在装配期与显式调用时算。**每次 ``tools/list`` 重新聚合是错的**：
        manifest 注册后不可变，重算是浪费；更糟的是它制造了「两次 list 返回不同
        结果」的可能——客户端按第一次的结果做决策，第二次少一个就是运行时失败。
        """
        allowed = self._allowed_ids()
        exposed: dict[str, _ExposedTool] = {}
        for spec in self._specs:
            if spec.id not in allowed:
                continue
            flat = flatten_tool_name(spec.id)
            exposed[flat] = _ExposedTool(spec=spec, flat_name=flat)
        self._tools = exposed
        return len(exposed)

    def _allowed_ids(self) -> set[str]:
        """所有模块 ``mcp.tools`` 的并集，展开成完整工具 id。

        白名单里可以写短名（``remember``）或完整 id（``module:memory.remember``）。
        短名是常态——manifest 不该知道自己的模块前缀，那是 registry 的职责。
        """
        wanted: set[str] = set()
        for manifest in self._modules.all_manifests():
            exposure = manifest.mcp
            if exposure is None:
                continue
            for name in exposure.tools:
                if ":" in name:
                    wanted.add(name)
                else:
                    wanted.add(f"module:{manifest.id}.{name}")
        return wanted

    @property
    def exposed_tools(self) -> tuple[str, ...]:
        """当前暴露的扁平工具名（测试与诊断用）。"""
        return tuple(sorted(self._tools))

    @property
    def initialized(self) -> bool:
        return self._initialized

    # ------------------------------------------------------------- 消息处理
    async def handle(
        self,
        message: Mapping[str, Any],
        *,
        principal: Principal | None = None,
    ) -> dict[str, Any] | None:
        """处理一条已解析的 JSON-RPC 消息。

        :return: 需要回包时返回响应 dict；notification / response 返回 ``None``。
        """
        if is_response(message):
            # 本实现不发服务端请求，所以收到 response 只能是客户端的多余消息——忽略即可
            return None
        if is_notification(message):
            self._on_notification(message)
            return None
        if not is_request(message):
            # 既不是 request 也不是 notification：信封已在 parse_message 校验过，
            # 走到这里说明是「有 method 没 id 且…」这类畸形，按无效请求回
            raise JsonRpcError(-32600, "无法识别的 JSON-RPC 消息")

        message_id = message.get("id")
        method = str(message["method"])
        raw_params = message.get("params")
        params: Mapping[str, Any] = raw_params if isinstance(raw_params, Mapping) else {}

        try:
            result = await self._dispatch(method, params, principal=principal)
        except JsonRpcError as exc:
            return error_response(message_id, exc.code, exc.message, exc.data)
        except Exception as exc:  # noqa: BLE001 - 兜底：任何未预期异常都不能让连接崩掉
            return error_response(
                message_id, ERROR_INTERNAL, f"内部错误：{type(exc).__name__}: {exc}"
            )
        return response(message_id, result)

    async def _dispatch(
        self,
        method: str,
        params: Mapping[str, Any],
        *,
        principal: Principal | None,
    ) -> Mapping[str, Any]:
        if method == "initialize":
            return self._initialize(params)
        if method == "ping":
            return {}
        if method == "tools/list":
            return self._tools_list()
        if method == "tools/call":
            return await self._tools_call(params, principal=principal)
        # 不支持的方法明确报错，不静默成功——那会让客户端以为能力已协商
        raise JsonRpcError(ERROR_METHOD_NOT_FOUND, f"未知方法：{method}")

    def _on_notification(self, message: Mapping[str, Any]) -> None:
        if message.get("method") == "notifications/initialized":
            self._initialized = True
        # 其余通知（cancelled / progress 等）静默忽略：本实现没有可取消的长任务

    def _initialize(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        requested = params.get("protocolVersion")
        version = requested if requested in PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
        client_info = params.get("clientInfo")
        if isinstance(client_info, Mapping):
            self._client_info = client_info
        result: dict[str, Any] = {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": self._server_name, "version": self._server_version},
        }
        if self._instructions:
            result["instructions"] = self._instructions
        return result

    def _tools_list(self) -> Mapping[str, Any]:
        tools = [
            {
                "name": item.flat_name,
                "description": item.spec.description
                or f"{item.spec.id}（未提供描述）",
                "inputSchema": dict(item.spec.parameters),
            }
            for item in sorted(self._tools.values(), key=lambda entry: entry.flat_name)
        ]
        # 不分页：几十个工具分页是无谓复杂度，nextCursor 一律不返回
        return {"tools": tools}

    async def _tools_call(
        self, params: Mapping[str, Any], *, principal: Principal | None
    ) -> Mapping[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            raise JsonRpcError(ERROR_INVALID_PARAMS, "params.name 必须是非空字符串")

        item = self._tools.get(name)
        if item is None:
            # 允许用原始 id 调（手工调试不必先查映射），但仍然只限白名单内
            item = next(
                (candidate for candidate in self._tools.values() if candidate.spec.id == name),
                None,
            )
        if item is None:
            raise JsonRpcError(ERROR_INVALID_PARAMS, f"Unknown tool: {name}")

        raw_arguments = params.get("arguments")
        if raw_arguments is None:
            arguments: dict[str, Any] = {}
        elif isinstance(raw_arguments, Mapping):
            arguments = dict(raw_arguments)
        else:
            raise JsonRpcError(ERROR_INVALID_PARAMS, "params.arguments 必须是对象")

        # 授权：拒绝属于「业务上不允许」，用 isError 表达，不是 JSON-RPC error
        if self._policy is not None:
            # 没有 principal 时构造匿名主体。注意 subject_id 不能传空串——
            # Principal 自己会拒绝空 id，而「匿名」不等于「没有身份」
            actor = principal if principal is not None else Principal(
                "anonymous", is_anonymous=True
            )
            decision = self._policy.evaluate(
                actor,
                Action(item.spec.id, "call", {"arguments": arguments}),
            )
            if not decision.allowed:
                return {
                    "content": [{"type": "text", "text": f"策略拒绝：{decision.reason}"}],
                    "isError": True,
                }

        if self._sandbox is not None:
            # 沙箱拒绝（工具不可跨进程、限额配错）属于「业务上不允许」，
            # 用 isError 而不是 JSON-RPC error——后者是「你调错了协议」。
            try:
                result = await self._sandbox.execute(item.spec, arguments)
            except SandboxError as exc:
                return {
                    "content": [{"type": "text", "text": f"沙箱拒绝执行：{exc}"}],
                    "isError": True,
                }
        else:
            result = await item.spec.ainvoke(arguments)
        if result.ok:
            return {
                "content": [{"type": "text", "text": _to_text(result.value)}],
                "isError": False,
            }
        return {
            "content": [{"type": "text", "text": result.error or "工具执行失败"}],
            "isError": True,
        }

    def __repr__(self) -> str:
        return (
            f"MCPServer(name={self._server_name!r}, tools={len(self._tools)}, "
            f"initialized={self._initialized})"
        )
