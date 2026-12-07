"""沙箱：工具执行的边界，可替换。

默认不启用：``Agent`` / ``MCPServer`` 的 ``sandbox`` 参数不传就是旧行为
（直接 ``spec.ainvoke``）。这是**故意的**——假装默认有隔离比没有隔离更危险，
而旧版没有沙箱的语义也不该被静默改掉。要隔离就显式注入。

四个判断点见 ``docs/实施/P3-沙箱规格.md``，其中最要紧的是第一条：
``capabilities()`` 必须如实报告实现**实际**防住了什么。换成 Docker 或 microVM 之后，
这是上层唯一的依据。
"""

from __future__ import annotations

from .docker import DockerSandbox
from .egress import (
    EgressDecision,
    EgressDenied,
    EgressEndpoint,
    EgressGateway,
    EgressPolicy,
    EgressProxy,
    EgressProxyConfig,
)
from .inprocess import InProcessSandbox
from .microvm import MicroVMSandbox
from .protocol import (
    Enforced,
    IsolationLevel,
    Limits,
    Sandbox,
    SandboxError,
    SandboxProbe,
    encoded_size,
)
from .registry import SandboxRegistry
from .subprocess import SubprocessSandbox

__all__ = (
    "DockerSandbox",
    "EgressDecision",
    "EgressDenied",
    "EgressEndpoint",
    "EgressGateway",
    "EgressPolicy",
    "EgressProxy",
    "EgressProxyConfig",
    "Enforced",
    "InProcessSandbox",
    "IsolationLevel",
    "Limits",
    "MicroVMSandbox",
    "Sandbox",
    "SandboxError",
    "SandboxProbe",
    "SandboxRegistry",
    "SubprocessSandbox",
    "encoded_size",
)
