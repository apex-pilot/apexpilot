"""HTTP 接口 → 工具。

双面结构（架构 §6.1）：

- **spi**：``HttpTransport`` —— 真实发请求的能力由调用方注入
- **impl**：``BridgePolicy``（能调什么）、``CredentialProvider``（凭证）、六类失败语义
- **face**：``ToolBridge`` —— 唯一入口

最小合格集 W-1~W-6 全部覆盖，仅 W-4 的限流部分留待后续（见规格 §8）。
"""

from __future__ import annotations

from .admin import (
    ADMIN_HTML,
    AsyncToolSpecStore,
    JsonFileToolSpecStore,
    MemoryToolSpecStore,
    ToolSpecStore,
    install_tool_admin,
    spec_from_dict,
    spec_to_dict,
    tool_admin_paths,
    tool_admin_routes,
)
from .bridge import CallRecord, ToolBridge
from .credentials import CredentialProvider, StaticCredentials
from .errors import (
    BridgeArgumentError,
    BridgeCredentialError,
    BridgeError,
    BridgeNetworkError,
    BridgePolicyError,
    BridgeResponseError,
    BridgeStatusError,
    BridgeTimeoutError,
)
from .policy import BridgePolicy
from .spec import HttpToolSpec
from .transport import HttpRequest, HttpResponse, HttpTransport, UrllibTransport

__all__ = (
    "ADMIN_HTML",
    "AsyncToolSpecStore",
    "BridgeArgumentError",
    "BridgeCredentialError",
    "BridgeError",
    "BridgeNetworkError",
    "BridgePolicy",
    "BridgePolicyError",
    "BridgeResponseError",
    "BridgeStatusError",
    "BridgeTimeoutError",
    "CallRecord",
    "CredentialProvider",
    "HttpRequest",
    "HttpResponse",
    "HttpToolSpec",
    "HttpTransport",
    "JsonFileToolSpecStore",
    "MemoryToolSpecStore",
    "StaticCredentials",
    "ToolBridge",
    "ToolSpecStore",
    "UrllibTransport",
    "install_tool_admin",
    "spec_from_dict",
    "spec_to_dict",
    "tool_admin_paths",
    "tool_admin_routes",
)
