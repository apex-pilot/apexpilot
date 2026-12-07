"""沙箱协议：工具**在哪跑、限额多少、实际防住了什么**。

三类东西分得很清楚：

- :class:`Limits` —— 调用方**想要**的限制；
- :class:`Enforced` —— 实现**实际**强制了的限制；
- :class:`Sandbox` —— 怎么执行。

为什么「想要」与「实际」必须是两个类型：沙箱的核心价值是可替换（进程内 /
子进程 / Docker / microVM），而可替换性一旦成立，调用方就再也无法从代码里看出
实现在防什么——四个实现的 ``execute()`` 签名一模一样，但子进程做不到
``network=none``，Docker 没有 rlimit，macOS 干脆设不上内存上限。

只返回成功/失败的话，上层唯一的判据就变成「配了沙箱 = 安全」，而赌输的表现是
「以为隔离了网络，实际没有」——不可回收。所以能力必须逐项报告，带得走 degraded 原因。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Mapping, Protocol, runtime_checkable

from ..tool import ToolResult, ToolSpec

__all__ = (
    "Enforced",
    "IsolationLevel",
    "Limits",
    "Sandbox",
    "SandboxError",
    "SandboxProbe",
    "encoded_size",
)


class SandboxError(Exception):
    """沙箱**无法按要求执行**。

    与「工具执行失败」是两件事：后者是 ``ToolResult(ok=False)`` 正常返回，前者说明
    「这次调用根本没法开始」。调用方对这两类的处理不同（前者可以改参数重试，后者
    往往要改配置或换实现），所以不合并成一个异常。
    """


class IsolationLevel(StrEnum):
    """隔离强度。从弱到强排列，宿主可据此做策略判定。"""

    INPROCESS = "inprocess"
    PROCESS = "process"
    CONTAINER = "container"
    MICROVM = "microvm"


@dataclass(frozen=True)
class Limits:
    """调用方要求的资源上限。``None`` 表示「不限」。

    默认只给 ``max_output_bytes``：一个完全没有上限的返回值可以把宿主的日志、
    网络与下游解析一起拖垮，而 64KB 对工具返回来说已经足够宽。
    """

    cpu_seconds: float | None = None
    wall_seconds: float | None = None
    memory_bytes: int | None = None
    max_output_bytes: int = 64 * 1024
    max_file_bytes: int | None = None
    max_processes: int | None = None

    def __post_init__(self) -> None:
        # 0 或负数不是「限制得很紧」，是「一启动就死」。在构造期报，比在子进程里
        # 表现成「随机被杀」好排查得多。
        for name in (
            "cpu_seconds",
            "wall_seconds",
            "memory_bytes",
            "max_output_bytes",
            "max_file_bytes",
            "max_processes",
        ):
            value = getattr(self, name)
            if value is not None and value <= 0:
                raise ValueError(f"Limits.{name} 必须为正数，当前 {value!r}")


@dataclass(frozen=True)
class Enforced:
    """一个实现**实际**强制了哪些限制。

    ``notes`` 不是可选装饰：它是降级原因的唯一载体。macOS 上 ``memory_bytes=False``
    必须配一条「本平台不支持 RLIMIT_AS」，否则运维只会看到「内存限制没生效」而不知道
    是平台限制还是自己配错了。
    """

    isolation: IsolationLevel
    cpu_seconds: bool = False
    wall_seconds: bool = False
    memory_bytes: bool = False
    max_output_bytes: bool = False
    max_file_bytes: bool = False
    max_processes: bool = False
    network_isolated: bool = False
    filesystem_isolated: bool = False
    #: 出网受 :class:`~apexpilot.agentkit.sandbox.egress.EgressPolicy` 限制。
    #: 与 ``network_isolated`` 是**两件事**：断网是全禁，受限出网是「只能去白名单」。
    #: 两者可以同时为 False（容器能上任意网），也可以后者为 True 前者为 False。
    egress_restricted: bool = False
    notes: tuple[str, ...] = ()

    def summary(self) -> str:
        """一行摘要，给日志、管理端点与试验台面板共用。"""
        flags = [
            ("cpu", self.cpu_seconds),
            ("wall", self.wall_seconds),
            ("mem", self.memory_bytes),
            ("output", self.max_output_bytes),
            ("file", self.max_file_bytes),
            ("proc", self.max_processes),
            ("net", self.network_isolated),
            ("egress", self.egress_restricted),
            ("fs", self.filesystem_isolated),
        ]
        on = ",".join(name for name, enabled in flags if enabled) or "（无）"
        return f"{self.isolation.value}: {on}"


@dataclass(frozen=True)
class SandboxProbe:
    """一次可用性探测的结果。

    ``available=False`` 时 ``code`` 必然是 ``sandbox_unavailable``：这是**环境问题**
    （没装/守护进程没起/镜像拉不到），与"工具执行失败"完全不同——前者要改部署，
    后者改参数就行。把它做成返回值而不是异常，是因为"探测"这个动作本身就不该失败。
    """

    name: str
    available: bool
    code: str = ""
    detail: str = ""
    capabilities: Enforced | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "available": self.available,
            "code": self.code,
            "detail": self.detail,
            "capabilities": (
                None
                if self.capabilities is None
                else {
                    "isolation": self.capabilities.isolation.value,
                    "summary": self.capabilities.summary(),
                    "notes": list(self.capabilities.notes),
                }
            ),
        }


@runtime_checkable
class Sandbox(Protocol):
    """工具执行器。

    实现只要三个成员：``name`` / ``capabilities()`` / ``execute()``。协议里**没有**
    rlimit、容器 ID、镜像名——那些是实现细节，泄漏进来就锁死了「只有子进程能实现」。
    """

    name: str

    def capabilities(self) -> Enforced: ...

    async def execute(
        self,
        spec: ToolSpec,
        arguments: Mapping[str, Any],
        *,
        limits: Limits | None = None,
        tool_call_id: str | None = None,
    ) -> ToolResult: ...


def encoded_size(value: Any) -> int:
    """返回值序列化后的大致字节数。

    用 JSON 而不是 ``len(str(value))``：工具返回的多是 dict/list，``str()`` 得到的是
    Python repr（单引号、``None``），字节数与真正发给模型/客户端的形式差得远。
    序列化不了就退回 ``str``，这里只是为了估上限，不值得报错。
    """
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
    except (TypeError, ValueError):
        return len(str(value).encode("utf-8"))
