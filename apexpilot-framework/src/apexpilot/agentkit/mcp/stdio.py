"""stdio 传输：把 MCP server 当子进程跑，用它的 stdin/stdout 收发。

MCP 的 stdio 是**每行一条 JSON**（不是 LSP 的 Content-Length 头），所以读写都以
换行分帧。

stderr 必须**单独读**：server 打一行日志就会把 JSON 流冲乱，分开读之后还能把它的
日志转发到我们的 logger——排查「tools/call 没响应」时，往往就是要看这几行。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, AsyncIterator, Mapping, Optional, Sequence

from .errors import MCPConnectionError
from .transport import parse_line

__all__ = ("StdioTransport",)

_log = logging.getLogger("apexpilot.agentkit.mcp")


class StdioTransport:
    """一个 MCP server 子进程。

    :param command: 启动命令，如
        ``["npx", "-y", "@modelcontextprotocol/server-filesystem", "/tmp"]``
    :param env: 传给子进程的环境变量；``None`` 表示继承当前进程
    """

    __slots__ = ("_command", "_cwd", "_env", "_process", "_stderr_task")

    def __init__(
        self,
        command: Sequence[str],
        *,
        env: Optional[Mapping[str, str]] = None,
        cwd: Optional[str] = None,
    ) -> None:
        if not command:
            raise ValueError("command 不能为空：stdio 传输需要一个要启动的可执行命令")
        self._command = tuple(str(part) for part in command)
        self._env = dict(env) if env is not None else None
        self._cwd = cwd
        self._process: Optional[asyncio.subprocess.Process] = None
        self._stderr_task: Optional[asyncio.Task[None]] = None

    @property
    def pid(self) -> Optional[int]:
        return self._process.pid if self._process is not None else None

    async def start(self) -> None:
        if self._process is not None:
            return
        self._process = await asyncio.create_subprocess_exec(
            *self._command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._env,
            cwd=self._cwd,
        )
        self._stderr_task = asyncio.create_task(self._drain_stderr(), name="mcp-stderr")

    async def send(self, message: Mapping[str, Any]) -> None:
        process = self._require_process()
        assert process.stdin is not None
        line = json.dumps(message, ensure_ascii=False) + "\n"
        try:
            process.stdin.write(line.encode("utf-8"))
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise MCPConnectionError(f"MCP server 已断开，写入失败：{exc}") from exc

    async def messages(self) -> AsyncIterator[Mapping[str, Any]]:
        process = self._require_process()
        assert process.stdout is not None
        while True:
            raw = await process.stdout.readline()
            if not raw:
                break
            message = parse_line(raw.decode("utf-8", "replace"))
            if message is not None:
                yield message
        # 走到这里说明 stdout EOF：子进程没了
        code = await process.wait() if process.returncode is None else process.returncode
        raise MCPConnectionError(f"MCP server 已退出（code={code}），连接结束")

    async def close(self) -> None:
        process = self._process
        self._process = None
        if process is not None and process.returncode is None:
            # 先温和后强杀：有些 server 收到 TERM 会自己清理临时文件
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            self._stderr_task = None

    # ------------------------------------------------------------------ 内部
    def _require_process(self) -> asyncio.subprocess.Process:
        if self._process is None:
            raise MCPConnectionError("StdioTransport 尚未 start()")
        return self._process

    async def _drain_stderr(self) -> None:
        process = self._process
        if process is None or process.stderr is None:
            return
        while True:
            raw = await process.stderr.readline()
            if not raw:
                return
            _log.debug("MCP server stderr: %s", raw.decode("utf-8", "replace").rstrip())
