"""模型网关：按调用方路由 + 配额 + 记账。

双面结构（架构 §6.1）在本包里的体现：

- **spi**：``QuotaPolicy`` / ``QuotaLedger`` / ``ModelProvider`` —— 能力由宿主实现；
- **impl**：``StaticQuotaPolicy``、``MemoryQuotaLedger``；
- **face**：``ModelGateway`` —— 唯一入口，内部不允许绕过它直接调 provider；
  ``GatewayProvider`` 是它派生给 ``Agent(model=...)`` 的视图（同一入口，只是把
  ``principal`` 与路由名绑住），走它的调用同样经过准入与结算。

不做的事（都写在规格 §7 里了）：自动降级、跨进程配额、重试退避、供应商适配、
QPS 限流（auth 已做）。少做这几件，换来"每个判断只有一处"。
"""

from __future__ import annotations

from .errors import (
    ModelGatewayError,
    ModelRouteNotFoundError,
    ModelScopeForbiddenError,
    QuotaExceededError,
)
from .provider import GatewayProvider
from .quota import (
    MemoryQuotaLedger,
    QuotaGrant,
    QuotaLedger,
    QuotaLimit,
    QuotaPolicy,
    StaticQuotaPolicy,
    grant_with,
)
from .service import ModelGateway, ModelRoute, QuotaSnapshot

__all__ = (
    "MemoryQuotaLedger",
    "GatewayProvider",
    "ModelGateway",
    "ModelGatewayError",
    "ModelRoute",
    "ModelRouteNotFoundError",
    "ModelScopeForbiddenError",
    "QuotaExceededError",
    "QuotaGrant",
    "QuotaLedger",
    "QuotaLimit",
    "QuotaPolicy",
    "QuotaSnapshot",
    "StaticQuotaPolicy",
    "grant_with",
)
