"""子进程沙箱：独立进程 + POSIX rlimit + 独立工作目录。

能防：跑飞的循环（CPU）、写满磁盘（文件大小）、超时后残留的孙进程（killpg 整组）。

做不到的也要说清楚（见 ``capabilities()``）：

- **网络隔离不了**。子进程没有可移植手段做 ``network=none``，那是容器的活。
- **macOS 限制不了内存**。``RLIMIT_AS`` 在 Darwin 上 ``setrlimit`` 直接报
  "current limit exceeds maximum limit"，构造期探一次，如实报 ``memory_bytes=False``。

还有一个硬约束：工具必须能按 ``module:qualname`` 被重新 import。闭包、lambda、
``functools.partial`` 搬不过去——这时**抛错，绝不静默退回进程内**（判断点 2）。
静默降级的后果是调用方以为自己有进程隔离，实际在进程内跑破坏性代码。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import signal
import subprocess
import sys
import tempfile
from typing import Any, Mapping

from ..tool import ToolArgumentError, ToolResult, ToolSpec, validate_arguments
from .protocol import Enforced, IsolationLevel, Limits, SandboxError, encoded_size

__all__ = ("SubprocessSandbox",)

_RUNNER = "apexpilot.agentkit.sandbox.runner"

#: 只传这几个环境变量。尤其不带任何 ``*_KEY`` / ``*_TOKEN`` / ``DATABASE_URL``——
#: 沙箱跑到不可信代码时，环境变量是最容易被顺手读走的一类秘密。
_ENV_ALLOW = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT", "WINDIR")

_PROBE = (
    "import os, resource, sys\n"
    "lim = getattr(resource, sys.argv[1], None)\n"
    "if lim is None: os._exit(2)\n"
    "try: resource.setrlimit(lim, (256 * 1024 * 1024, 256 * 1024 * 1024))\n"
    "except Exception: os._exit(1)\n"
    "os._exit(0)\n"
)


def _can_set_rlimit(python: str, name: str) -> bool:
    """在一个**一次性子进程**里试设 rlimit。

    必须在子进程里试：在当前进程直接 ``setrlimit(RLIMIT_AS, 256MB)`` 就算设成功了，
    宿主自己也被限制住了，还原过程里任何分配失败都会把进程搞垮。

    用 ``os._exit`` 绕过解释器析构：设上 256MB 之后退出时的清理也可能分配失败。
    """
    try:
        completed = subprocess.run(
            [python, "-c", _PROBE, name],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _kill_group(process: asyncio.subprocess.Process) -> None:
    """杀整个进程组，而不只是直接子进程。

    工具里 ``subprocess.Popen`` 起的孙进程也是它产生的副作用，只杀父进程会把它们
    留成孤儿——那正是隔离要避开的情况。
    """
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            process.kill()
        except ProcessLookupError:  # pragma: no cover - 已自行退出
            pass


class SubprocessSandbox:
    """在短命子进程里执行工具。

    :param python: 子进程解释器，默认与宿主同一个。
    :param limits: 默认限额，可在单次 ``execute`` 时覆盖。
    """

    __slots__ = ("_caps", "_limits", "_python")

    name = "subprocess"

    def __init__(self, *, python: str | None = None, limits: Limits | None = None) -> None:
        self._python = python or sys.executable
        self._limits = limits or Limits()
        self._caps: Enforced | None = None

    # ------------------------------------------------------------------ 能力
    def capabilities(self) -> Enforced:
        """惰性探测一次并缓存：探测要起一个子进程，不该在 import 或构造时白花。"""
        if self._caps is None:
            memory_ok = _can_set_rlimit(self._python, "RLIMIT_AS")
            notes = []
            if not memory_ok:
                notes.append(
                    f"本平台不支持内存上限（{sys.platform} 上 RLIMIT_AS 设不上），"
                    "memory_bytes 请求了也不生效"
                )
            notes.append("不做网络隔离：要 network=none 请用容器实现")
            notes.append("工具必须可按 module:qualname 重新 import，闭包会被拒绝")
            self._caps = Enforced(
                isolation=IsolationLevel.PROCESS,
                cpu_seconds=True,
                wall_seconds=True,
                memory_bytes=memory_ok,
                max_output_bytes=True,
                max_file_bytes=True,
                max_processes=True,
                notes=tuple(notes),
            )
        return self._caps

    # ------------------------------------------------------------------ 执行
    async def execute(
        self,
        spec: ToolSpec,
        arguments: Mapping[str, Any],
        *,
        limits: Limits | None = None,
        tool_call_id: str | None = None,
    ) -> ToolResult:
        effective = limits or self._limits
        target = self._import_path(spec)

        # 参数校验在**宿主**做一次（判断点 4）：子进程里只负责 fn(**arguments)。
        # 好处不只是「不重复」，还在于参数非法时根本不启进程——省一次 fork。
        try:
            cleaned = validate_arguments(spec, arguments)
        except ToolArgumentError as exc:
            return ToolResult(
                ok=False, error=str(exc), arguments=dict(arguments), tool_call_id=tool_call_id
            )

        payload = {
            "tool": target,
            "arguments": cleaned,
            "limits": {
                "cpu_seconds": effective.cpu_seconds,
                "memory_bytes": effective.memory_bytes,
                "max_file_bytes": effective.max_file_bytes,
                "max_processes": effective.max_processes,
            },
        }
        try:
            request = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise SandboxError(f"工具 {spec.id} 的参数无法跨进程传递：{exc}") from exc

        with tempfile.TemporaryDirectory(prefix="apex-sandbox-") as workdir:
            process = await asyncio.create_subprocess_exec(
                self._python,
                "-m",
                _RUNNER,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=workdir,
                env=self._child_env(),
                start_new_session=True,
            )
            try:
                out, _err = await asyncio.wait_for(
                    process.communicate(request), timeout=effective.wall_seconds
                )
            except (TimeoutError, asyncio.TimeoutError):
                _kill_group(process)
                await process.wait()
                return ToolResult(
                    ok=False,
                    error=f"沙箱超时：{effective.wall_seconds}s 内未完成，已回收整个进程组",
                    arguments=cleaned,
                    tool_call_id=tool_call_id,
                )

        return self._parse(out, process.returncode, spec, effective, cleaned, tool_call_id)

    # ------------------------------------------------------------------ 内部
    def _import_path(self, spec: ToolSpec) -> str:
        """算出 ``pkg.mod:qualname``，并确认宿主里能**取回同一个对象**。"""
        target = inspect.unwrap(spec.fn)
        module_name = getattr(target, "__module__", None)
        qualname = getattr(target, "__qualname__", None)
        if not module_name or not qualname or "<" in qualname:
            raise SandboxError(
                f"工具 {spec.id} 无法跨进程执行：缺少可导入的 __module__/__qualname__ "
                f"（当前 {module_name!r}:{qualname!r}）。闭包、lambda、partial 都搬不过去；"
                "要么把它写成模块级函数，要么换 InProcessSandbox"
            )

        resolved: Any = sys.modules.get(module_name)
        for part in qualname.split("."):
            if resolved is None:
                break
            resolved = getattr(resolved, part, None)

        # 模块属性可能是**原始函数**，也可能是 ``@tool`` 装饰后的 ``ToolSpec``——
        # 后者才是常态（拿 spec.fn.__qualname__ 去模块里找，拿到的一定是 ToolSpec）。
        # 两种都要认，但两种都比对「取回来的是不是同一个函数」。
        inner = getattr(resolved, "fn", None)
        matched = resolved is target or (callable(inner) and inspect.unwrap(inner) is target)

        # 用 is 而不是 ==：同名函数被重新定义过（热重载、二次导入）时，子进程会
        # import 到新版本，行为可能已经变了——这种情况下必须拒绝，不能假装没事
        if not matched:
            raise SandboxError(
                f"工具 {spec.id} 无法跨进程执行：{module_name}:{qualname} 在宿主模块里"
                "取不回同一个对象（可能被重新定义或二次导入过），子进程会跑到另一个版本"
            )
        return f"{module_name}:{qualname}"

    def _child_env(self) -> dict[str, str]:
        env = {key: value for key, value in os.environ.items() if key in _ENV_ALLOW}
        # 工具模块可能在宿主 sys.path 的任意一项里（测试目录、插件目录），
        # 不把搜索路径带过去，子进程会 import 不到——那是「配置问题」伪装成「工具错误」
        env["PYTHONPATH"] = os.pathsep.join(path for path in sys.path if path)
        return env

    def _parse(
        self,
        out: bytes,
        returncode: int | None,
        spec: ToolSpec,
        limits: Limits,
        arguments: dict[str, Any],
        tool_call_id: str | None,
    ) -> ToolResult:
        lines = [line for line in out.decode("utf-8", "replace").splitlines() if line.strip()]
        if not lines:
            return ToolResult(
                ok=False,
                error=f"沙箱子进程无输出（退出码 {returncode}）",
                arguments=arguments,
                tool_call_id=tool_call_id,
            )
        try:
            reply = json.loads(lines[-1])
        except json.JSONDecodeError:
            return ToolResult(
                ok=False,
                error="沙箱子进程的输出不是合法 JSON（协议被污染？）",
                arguments=arguments,
                tool_call_id=tool_call_id,
            )

        if not reply.get("ok"):
            return ToolResult(
                ok=False,
                error=str(reply.get("error") or "工具执行失败"),
                arguments=arguments,
                tool_call_id=tool_call_id,
            )

        value = reply.get("value")
        size = encoded_size(value)
        if size > limits.max_output_bytes:
            # 拒绝而不截断（判断点 3）：截断后的结构化值是坏数据，但它看起来像正常结果
            return ToolResult(
                ok=False,
                error=(
                    f"工具 {spec.id} 的输出 {size} 字节，超过上限 "
                    f"{limits.max_output_bytes} 字节（拒绝而不截断）"
                ),
                arguments=arguments,
                tool_call_id=tool_call_id,
            )
        return ToolResult(ok=True, value=value, arguments=arguments, tool_call_id=tool_call_id)
