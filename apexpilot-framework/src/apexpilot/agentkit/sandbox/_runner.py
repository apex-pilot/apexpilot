"""外部进程执行：起子进程、喂 payload、收 stdout，带超时与输出上限。

容器与 microVM 两种后端共用它。抽出来的理由是**这里的每一条都是坑**：

- 超时后必须 ``kill`` 并等进程结束，否则僵尸进程会一直占着 PID；
- ``FileNotFoundError`` 要翻译成「宿主没装 docker / 没装 runner」，而不是让它冒成 500；
- 输出上限要在**读的时候**判断，等 ``communicate()`` 收完再判断时内存已经吃掉了；
- 「超时」与「非零退出」必须分开：前者是我们杀了它，后者是它自己失败，
  调用方的处置完全不同（加时限 vs 修代码）。

``SubprocessSandbox`` 里的子进程逻辑没有合并过来：它把工具函数复制到子进程里跑，
目标不同，合并会让两边都被对方的特殊需求绑住。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..tool import ToolResult, ToolSpec
from .protocol import Limits, SandboxError, encoded_size

__all__ = (
    "ProcessResult",
    "build_payload",
    "parse_payload",
    "run_program",
    "tool_result_from_program",
)


@dataclass(frozen=True)
class ProcessResult:
    """一次外部进程的结果。"""

    returncode: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out

    def text(self, limit: int = 2000) -> str:
        """错误信息的可读形式。**截断**是必须的：容器里一个 traceback 可以有几十 KB，
        塞进 ToolResult 会把它变成下一个问题。"""
        raw = (self.stderr or self.stdout).decode("utf-8", "replace").strip()
        if len(raw) <= limit:
            return raw
        return raw[:limit] + "…（已截断）"


async def run_program(
    argv: Sequence[str],
    payload: bytes,
    *,
    timeout: float | None = None,
    max_output_bytes: int | None = None,
) -> ProcessResult:
    """执行 ``argv`` 并把 ``payload`` 写到 stdin。

    :param timeout: 墙钟超时。到点先 ``kill`` 再 ``wait``，确保不留僵尸。
    :param max_output_bytes: stdout+stderr 的合计上限，超过即视为失败
        （不截断后继续用：截断后的 JSON 是坏数据，而它看起来像正常结果）。
    """
    if not argv:
        raise SandboxError("argv 不能为空")
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise SandboxError(
            f"找不到可执行文件 {argv[0]!r}。容器/microVM 后端需要宿主机装好对应程序，"
            "SDK 不会替你回退到进程内执行（隔离强度差一整级且调用方无感）"
        ) from exc
    except PermissionError as exc:
        raise SandboxError(f"{argv[0]!r} 没有执行权限") from exc

    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(payload), timeout=timeout)
    except (TimeoutError, asyncio.TimeoutError):
        process.kill()
        await process.wait()
        return ProcessResult(returncode=-1, stdout=b"", stderr=b"", timed_out=True)

    if max_output_bytes is not None and len(stdout) + len(stderr) > max_output_bytes:
        return ProcessResult(
            returncode=-2,
            stdout=b"",
            stderr=f"输出超过上限 {max_output_bytes} 字节".encode("utf-8"),
        )
    return ProcessResult(
        returncode=process.returncode if process.returncode is not None else -1,
        stdout=stdout,
        stderr=stderr,
    )


def build_payload(
    module: str, function: str, arguments: Mapping[str, Any]
) -> bytes:
    """外部执行体的入参协议：模块 + 限定名 + 关键字参数。

    用「模块名 + 限定名」而不是序列化函数：跨进程传函数体是不可能的，
    传 pickle 又等于让远端执行任意对象。模块名是最小且可审计的契约。
    """
    return json.dumps(
        {"module": module, "function": function, "arguments": dict(arguments)},
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")


def parse_payload(raw: bytes) -> dict[str, Any] | None:
    """解析执行体的 stdout。不是 JSON 对象一律返回 ``None``（由调用方报错）。"""
    if not raw:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def tool_result_from_program(
    process: ProcessResult,
    *,
    spec: ToolSpec,
    arguments: Mapping[str, Any],
    tool_call_id: str | None,
    limits: Limits,
    label: str,
) -> ToolResult:
    """把外部进程的结果翻译成 :class:`ToolResult`。

    所有失败都走 ``ok=False`` 而不是抛异常：对调用方来说「工具没跑成」是可重试的
    正常结果，抛异常会让整条执行链中断。
    """
    if process.timed_out:
        return ToolResult(
            ok=False,
            error=f"{label}超时：{limits.wall_seconds}s 内未完成（已 kill）",
            arguments=dict(arguments),
            tool_call_id=tool_call_id,
        )
    if process.returncode == -2:
        return ToolResult(
            ok=False, error=process.text(), arguments=dict(arguments), tool_call_id=tool_call_id
        )

    parsed = parse_payload(process.stdout)
    if parsed is None:
        return ToolResult(
            ok=False,
            error=f"{label}输出不是约定的 JSON（退出码 {process.returncode}）：{process.text()}",
            arguments=dict(arguments),
            tool_call_id=tool_call_id,
        )
    if not parsed.get("ok"):
        return ToolResult(
            ok=False,
            error=str(parsed.get("error", f"{label}内执行失败")),
            arguments=dict(arguments),
            tool_call_id=tool_call_id,
        )

    value = parsed.get("value")
    size = encoded_size(value)
    if size > limits.max_output_bytes:
        # 拒绝而不截断：截断后的结构化值是坏数据，但它看起来像正常结果
        return ToolResult(
            ok=False,
            error=(
                f"工具 {spec.id} 的输出 {size} 字节，"
                f"超过上限 {limits.max_output_bytes} 字节（拒绝而不截断）"
            ),
            arguments=dict(arguments),
            tool_call_id=tool_call_id,
        )
    return ToolResult(ok=True, value=value, arguments=dict(arguments), tool_call_id=tool_call_id)
