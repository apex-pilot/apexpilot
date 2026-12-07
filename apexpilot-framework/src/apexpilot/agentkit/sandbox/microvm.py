"""microVM 沙箱：把工具调用交给宿主提供的 runner。

与 Docker 后端的根本区别：**SDK 不实现虚拟化**。Firecracker / Cloud Hypervisor /
Kata 的启动、镜像、网络与设备直通都是平台工程，把它们塞进 SDK 会立刻绑死一种
虚拟化方案。所以这里只定义一个**执行体协议**：

    宿主的 runner 从 stdin 读 JSON（module / function / arguments）
    往 stdout 写 JSON（ok / value 或 ok / error）

这与 Docker 后端完全一致——同一个 runner 协议，换掉执行环境而已。

``capabilities()`` 的诚实性：SDK 只能验证自己强制的两项（墙钟超时、输出上限）。
内存、CPU、进程数、网络、文件系统是否被隔离，取决于宿主的 runner，**SDK 无法验证**。
所以这些项必须由使用方用 ``assume=`` 显式声明，且 ``notes`` 会写明「由宿主保证」——
不声明就是 ``False``。默认报满等于骗人，而隔离强度是会被人当作安全前提依赖的。
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping, Sequence
from typing import Any, Callable

from ..tool import ToolResult, ToolSpec
from ._runner import build_payload, run_program, tool_result_from_program
from .protocol import Enforced, IsolationLevel, Limits, SandboxError

__all__ = ("MicroVMSandbox",)

#: 可以由使用方声明「宿主已强制」的能力项。故意只开放这几个：
#: 墙钟与输出上限是 SDK 自己做的，不需要声明，也不允许被覆盖。
_ASSUMABLE = frozenset(
    {
        "cpu_seconds",
        "memory_bytes",
        "max_file_bytes",
        "max_processes",
        "network_isolated",
        "filesystem_isolated",
    }
)


class MicroVMSandbox:
    """通过宿主 runner 在 microVM 里执行工具。

    :param command: runner 命令前缀，例如 ``["firecracker-run", "--json"]``。
        执行时会把 payload 写到它的 stdin。
    :param assume: 宿主 runner 已经强制的能力项（见 ``_ASSUMABLE``）。
        不声明即视为没有——默认值不是「大概有吧」。
    :param tool_entry: 工具 → ``(模块路径, 函数限定名)``，默认取函数自身的定义位置。
    """

    name = "microvm"

    __slots__ = ("_assume", "_command", "_limits", "_notes", "_tool_entry")

    def __init__(
        self,
        command: Sequence[str],
        *,
        assume: Sequence[str] = (),
        notes: Sequence[str] = (),
        limits: Limits | None = None,
        tool_entry: Callable[[ToolSpec], tuple[str, str]] | None = None,
    ) -> None:
        if not command:
            raise SandboxError("MicroVMSandbox 需要 runner 命令（command 不能为空）")
        unknown = [item for item in assume if item not in _ASSUMABLE]
        if unknown:
            raise SandboxError(
                f"assume 里有无法识别的能力项 {unknown!r}；可选：{sorted(_ASSUMABLE)}"
            )
        self._command = tuple(command)
        self._assume = frozenset(assume)
        self._notes = tuple(notes)
        self._limits = limits or Limits()
        self._tool_entry = tool_entry or _default_entry

    def capabilities(self) -> Enforced:
        return Enforced(
            isolation=IsolationLevel.MICROVM,
            # 这两项由本类自己强制（超时用 wait_for，输出用字节上限）
            wall_seconds=True,
            max_output_bytes=True,
            cpu_seconds="cpu_seconds" in self._assume,
            memory_bytes="memory_bytes" in self._assume,
            max_file_bytes="max_file_bytes" in self._assume,
            max_processes="max_processes" in self._assume,
            network_isolated="network_isolated" in self._assume,
            filesystem_isolated="filesystem_isolated" in self._assume,
            notes=(
                "microVM 由宿主 runner 提供；SDK 只强制墙钟超时与输出上限",
                "assume 里声明的项由宿主保证，SDK 无法验证："
                + (",".join(sorted(self._assume)) or "（无）"),
                *self._notes,
            ),
        )

    async def probe(self) -> tuple[bool, str]:
        """检查 runner 可执行文件在不在。

        只做**存在性**检查，不"跑一下试试"：启动 microVM 是秒级代价，而探测会被
        管理端点反复调用。真跑一次是 ``execute`` 的事。
        """
        binary = str(self._command[0])
        resolved = binary if os.path.isabs(binary) else shutil.which(binary)
        if resolved is None:
            return False, f"找不到 runner 可执行文件 {binary!r}（PATH 里没有）"
        if not os.access(resolved, os.X_OK):
            return False, f"{resolved} 存在但不可执行"
        return True, resolved

    async def execute(
        self,
        spec: ToolSpec,
        arguments: Mapping[str, Any],
        *,
        limits: Limits | None = None,
        tool_call_id: str | None = None,
    ) -> ToolResult:
        effective = limits or self._limits
        module, function = self._tool_entry(spec)
        if "<locals>" in function:
            return ToolResult(
                ok=False,
                error=(
                    f"工具 {spec.id} 定义在嵌套作用域里（{function}），"
                    "runner 内无法按名字导入。把工具移到模块顶层，或用 tool_entry 显式映射"
                ),
                arguments=dict(arguments),
                tool_call_id=tool_call_id,
            )

        try:
            process = await run_program(
                self._command,
                build_payload(module, function, arguments),
                timeout=effective.wall_seconds,
                # 两道闸：这里是**传输/内存**的保险（放 4 倍），
                # 下面 tool_result_from_program 里才是对外的输出契约。
                # 用同一个阈值会让值检查永远走不到——JSON 一定比它的值大。
                max_output_bytes=max(effective.max_output_bytes * 4, 64 * 1024),
            )
        except SandboxError as exc:
            return ToolResult(
                ok=False, error=str(exc), arguments=dict(arguments), tool_call_id=tool_call_id
            )

        return tool_result_from_program(
            process,
            spec=spec,
            arguments=arguments,
            tool_call_id=tool_call_id,
            limits=effective,
            label="microVM ",
        )

    def __repr__(self) -> str:
        return f"MicroVMSandbox(command={self._command!r})"


def _default_entry(spec: ToolSpec) -> tuple[str, str]:
    module = getattr(spec.fn, "__module__", None) or ""
    qualname = getattr(spec.fn, "__qualname__", None) or ""
    if not module or not qualname:
        raise SandboxError(
            f"工具 {spec.id} 的函数缺少 __module__ / __qualname__，无法在 runner 内定位；"
            "请传入 tool_entry 显式映射"
        )
    return module, qualname
