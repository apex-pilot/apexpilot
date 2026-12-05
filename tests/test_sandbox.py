"""沙箱：协议、两个内置实现、注册表，以及 Agent / MCP 两个真实执行出口的接入。

重点守卫四件事（规格里的四个判断点）：

1. ``capabilities()`` 必须如实报告**实际**防住了什么（含平台差异）；
2. 不可跨进程的工具必须**拒绝**，不静默退回进程内；
3. 输出超限必须**拒绝**，不返回截断后的坏数据；
4. 参数校验只有一份（在 ToolSpec 里），沙箱不重复做。
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, AsyncIterator, Sequence

import pytest

import sandbox_tools as tools_mod
from apexpilot.agentkit import (
    Agent,
    BaseModelProvider,
    Enforced,
    InProcessSandbox,
    IsolationLevel,
    Limits,
    Message,
    ModelCapabilities,
    ModelChunk,
    SandboxError,
    SandboxRegistry,
    SubprocessSandbox,
    ToolCall,
    ToolResult,
    Usage,
    register_tools,
    tool,
)
from apexpilot.gateway.mcp import MCPServer
from apexpilot.kernel import (
    SUPPORTED_ABI,
    AppContext,
    McpExposure,
    ModuleManifest,
    Settings,
)

TOOLS = {
    "add": tools_mod.add,
    "boom": tools_mod.boom,
    "shout": tools_mod.shout,
    "write_file": tools_mod.write_file,
    "env_secret": tools_mod.env_secret,
    "sleep_for": tools_mod.sleep_for,
    "big": tools_mod.big,
    "spin": tools_mod.spin,
    "spawn_grandchild": tools_mod.spawn_grandchild,
    "track": tools_mod.track,
}


# --------------------------------------------------------------------- 夹具
class _SpySandbox:
    """记录调用、不做隔离的桩。用来证明「调用确实经过了注入的沙箱」。"""

    name = "spy"

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def capabilities(self) -> Enforced:
        return Enforced(
            isolation=IsolationLevel.INPROCESS,
            wall_seconds=True,
            max_output_bytes=True,
        )

    async def execute(
        self,
        spec: Any,
        arguments: Any,
        *,
        limits: Limits | None = None,
        tool_call_id: str | None = None,
    ) -> ToolResult:
        self.calls.append((spec.id, dict(arguments)))
        return ToolResult(
            ok=True,
            value={"spied": spec.id},
            arguments=dict(arguments),
            tool_call_id=tool_call_id,
        )


class _Script(BaseModelProvider):
    """按脚本逐个响应；脚本用完后一直返回文本。"""

    def __init__(self, script: Sequence[Sequence[ModelChunk]] = (), text: str = "完成") -> None:
        self._script = list(script)
        self._text = text

    @property
    def model_id(self) -> str:
        return "fake:script"

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities(supports_tools=True)

    async def _astream(
        self, messages: Sequence[Any], *, tools: Sequence[Any] = (), **options: Any
    ) -> AsyncIterator[ModelChunk]:
        if self._script:
            for chunk in self._script.pop(0):
                yield chunk
            return
        yield ModelChunk(delta_text=self._text, finish_reason="stop")


def _tool_call_chunks(*calls: ToolCall) -> list[ModelChunk]:
    chunks = [ModelChunk(delta_tool_calls=(call,)) for call in calls]
    chunks.append(ModelChunk(usage=Usage(), finish_reason="tool_calls"))
    return chunks


# --------------------------------------------------------- InProcessSandbox
async def test_inprocess_runs_tool() -> None:
    result = await InProcessSandbox().execute(TOOLS["add"], {"a": 2, "b": 3})
    assert result.ok
    assert result.value == {"sum": 5}


async def test_inprocess_rejects_bad_arguments() -> None:
    """参数错误来自 validate_arguments（沙箱不重复校验）。"""
    result = await InProcessSandbox().execute(TOOLS["add"], {"a": "不是数字", "b": 3})
    assert not result.ok
    assert "参数校验失败" in (result.error or "")


async def test_inprocess_timeout() -> None:
    result = await InProcessSandbox().execute(
        TOOLS["sleep_for"], {"seconds": 2.0}, limits=Limits(wall_seconds=0.1)
    )
    assert not result.ok
    assert "沙箱超时" in (result.error or "")


async def test_inprocess_rejects_oversized_output() -> None:
    """超限拒绝而不是截断：截断后的结构化值是「看起来成功」的坏数据。"""
    result = await InProcessSandbox().execute(
        TOOLS["big"], {"size": 5000}, limits=Limits(max_output_bytes=100)
    )
    assert not result.ok
    assert "超过上限" in (result.error or "")
    assert result.value is None


async def test_inprocess_caps_concurrency() -> None:
    tools_mod.reset_active()
    sandbox = InProcessSandbox(max_concurrency=2)
    results = await asyncio.gather(
        *(sandbox.execute(TOOLS["track"], {"delay": 0.05}) for _ in range(5))
    )
    assert all(item.ok for item in results)
    peak = max(item.value["peak"] for item in results)
    assert peak <= 2, f"并发峰值 {peak} 超过上限 2"


def test_inprocess_capabilities_are_honest() -> None:
    caps = InProcessSandbox().capabilities()
    assert caps.isolation is IsolationLevel.INPROCESS
    assert caps.wall_seconds is True
    assert caps.network_isolated is False
    assert caps.filesystem_isolated is False
    assert caps.notes, "必须说明自己不防什么，否则上层会以为它有隔离"


# -------------------------------------------------------- SubprocessSandbox
async def test_subprocess_runs_tool() -> None:
    result = await SubprocessSandbox().execute(TOOLS["add"], {"a": 1, "b": 41})
    assert result.ok, result.error
    assert result.value == {"sum": 42}


async def test_subprocess_returns_tool_exception() -> None:
    result = await SubprocessSandbox().execute(TOOLS["boom"], {})
    assert not result.ok
    assert "ValueError" in (result.error or "")
    assert "故意失败" in (result.error or "")


async def test_subprocess_survives_stdout_noise() -> None:
    """工具往 stdout 写脏数据时，协议流不能被污染。"""
    result = await SubprocessSandbox().execute(TOOLS["shout"], {"text": "hi"})
    assert result.ok, result.error
    assert result.value == {"echo": "hi"}


async def test_subprocess_uses_isolated_cwd() -> None:
    name = f"sandbox-{uuid.uuid4().hex}.txt"
    result = await SubprocessSandbox().execute(TOOLS["write_file"], {"name": name})
    assert result.ok, result.error
    assert "apex-sandbox-" in result.value["cwd"]
    assert not Path.cwd().joinpath(name).exists(), "工具把文件写到宿主工作目录了"


async def test_subprocess_hides_host_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APEX_SANDBOX_SECRET", "s3cr3t-should-not-leak")
    result = await SubprocessSandbox().execute(TOOLS["env_secret"], {})
    assert result.ok, result.error
    assert result.value["secret"] is None


@pytest.mark.skipif(sys.platform == "win32", reason="pgrep 只在 POSIX 上可用")
async def test_subprocess_kills_whole_group_on_timeout() -> None:
    """超时要连孙进程一起回收，只杀直接子进程会留孤儿。"""
    result = await SubprocessSandbox().execute(
        TOOLS["spawn_grandchild"], {"seconds": 30}, limits=Limits(wall_seconds=0.8)
    )
    assert not result.ok
    assert "超时" in (result.error or "")

    await asyncio.sleep(0.5)
    # 方括号技巧：避免 pgrep 匹配到自己这条命令行
    found = subprocess.run(
        ["pgrep", "-f", "[a]pex-sandbox-grandchild-probe"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert found.returncode != 0, f"孙进程还活着：{found.stdout.strip()}"


async def test_subprocess_refuses_closure() -> None:
    """闭包搬不过去必须拒绝——静默退回进程内等于假沙箱。"""

    @tool(id="module:sandbox.closure", description="闭包工具")
    def closure() -> dict[str, bool]:
        """闭包。"""
        return {"ok": True}

    with pytest.raises(SandboxError, match="无法跨进程执行"):
        await SubprocessSandbox().execute(closure, {})


async def test_subprocess_cpu_limit_kills_spin() -> None:
    result = await SubprocessSandbox().execute(
        TOOLS["spin"], {}, limits=Limits(cpu_seconds=1, wall_seconds=20)
    )
    assert not result.ok
    assert result.error


def test_subprocess_capabilities_report_platform() -> None:
    caps = SubprocessSandbox().capabilities()
    assert caps.isolation is IsolationLevel.PROCESS
    assert caps.cpu_seconds is True
    assert caps.network_isolated is False, "网络隔离不了，不能报 True"
    assert caps.notes
    if sys.platform == "darwin":
        assert caps.memory_bytes is False
        assert any("不支持内存上限" in note for note in caps.notes)


# ------------------------------------------------------------- SandboxRegistry
def test_registry_resolves_and_guards() -> None:
    registry = SandboxRegistry()
    assert set(registry.names()) == {"inprocess", "subprocess"}
    assert registry.resolve("inprocess").name == "inprocess"
    assert registry.resolve("subprocess").name == "subprocess"

    with pytest.raises(SandboxError, match="未知的沙箱"):
        registry.resolve("docker")

    spy = _SpySandbox()
    registry.register(spy)
    assert registry.resolve("spy") is spy

    with pytest.raises(SandboxError, match="已存在"):
        registry.register(_SpySandbox())
    # 显式 override 才允许替换
    registry.register(_SpySandbox(), override=True)
    assert registry.resolve("spy") is not spy


def test_registry_without_builtins() -> None:
    registry = SandboxRegistry(with_builtins=False)
    assert registry.names() == ()
    with pytest.raises(SandboxError, match="未知的沙箱"):
        registry.resolve("inprocess")


# --------------------------------------------------------------- 真实执行出口
async def test_agent_uses_injected_sandbox() -> None:
    spy = _SpySandbox()
    provider = _Script(
        [
            _tool_call_chunks(
                ToolCall(id="c1", name="module_sandbox__add", arguments={"a": 1, "b": 2})
            )
        ]
    )
    agent = Agent(
        name="sandboxed",
        instructions="你是助手",
        model=provider,
        tools=(TOOLS["add"],),
        sandbox=spy,
    )
    result = await agent.run([Message.user("算一下")])
    assert spy.calls == [("module:sandbox.add", {"a": 1, "b": 2})]
    assert result.tool_results[0].ok


async def test_agent_defaults_to_no_sandbox() -> None:
    """不传 sandbox = 旧行为。假装默认有隔离比没有隔离更危险。"""
    agent = Agent(
        name="plain", instructions="你是助手", model=_Script(), tools=(TOOLS["add"],)
    )
    assert agent.sandbox is None


async def test_mcp_tools_call_uses_injected_sandbox() -> None:
    ctx = AppContext(
        app_id="sandbox-test", settings=Settings(app_name="sandbox").validate()
    )
    register_tools(ctx.tool_registry, (TOOLS["add"],))
    ctx.modules.register(
        ModuleManifest(
            id="sandbox",
            version="0.1.0",
            abi=f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}",
            mcp=McpExposure(tools=("add",)),
        )
    )
    spy = _SpySandbox()
    server = MCPServer(
        specs=(TOOLS["add"],),
        modules=ctx.modules,
        registry=ctx.tool_registry,
        sandbox=spy,
    )
    reply = await server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "module_sandbox__add", "arguments": {"a": 3, "b": 4}},
        }
    )
    assert reply is not None
    assert reply["result"]["isError"] is False
    assert spy.calls and spy.calls[0][0] == "module:sandbox.add"


async def test_mcp_surfaces_sandbox_refusal_as_is_error() -> None:
    """沙箱拒绝属于「业务上不允许」，用 isError 而不是 JSON-RPC error。"""

    @tool(id="module:sandbox.mcp_closure", description="闭包工具")
    def closure() -> dict[str, bool]:
        """闭包。"""
        return {"ok": True}

    ctx = AppContext(
        app_id="sandbox-test", settings=Settings(app_name="sandbox").validate()
    )
    register_tools(ctx.tool_registry, (closure,))
    ctx.modules.register(
        ModuleManifest(
            id="sandbox",
            version="0.1.0",
            abi=f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}",
            mcp=McpExposure(tools=("mcp_closure",)),
        )
    )
    server = MCPServer(
        specs=(closure,),
        modules=ctx.modules,
        registry=ctx.tool_registry,
        sandbox=SubprocessSandbox(),
    )
    reply = await server.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "module_sandbox__mcp_closure", "arguments": {}},
        }
    )
    assert reply is not None
    assert "error" not in reply
    assert reply["result"]["isError"] is True
    assert "沙箱拒绝执行" in reply["result"]["content"][0]["text"]
