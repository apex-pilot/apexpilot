"""模型网关：按调用方路由 + 配额 + 记账。

双面结构（架构 §6.1）在本包里的体现：

- **spi**：``QuotaPolicy`` / ``QuotaLedger`` / ``ModelProvider`` —— 能力由宿主实现；
- **impl**：``StaticQuotaPolicy``、``MemoryQuotaLedger``；
- **face**：``ModelGateway`` —— 唯一入口，内部不允许绕过它直接调 provider；
  ``GatewayProvider`` 是它派生给 ``Agent(model=...)`` 的视图（同一入口，只是把
  ``principal`` 与路由名绑住），走它的调用同样经过准入与结算。

韧性（Q-15）挂在本包上而不是 provider 上：重试 / 显式降级链 / 熔断由
``resilience`` 提供，**默认全关**（``RetryPolicy.max_attempts=0``、路由不写
``fallbacks``/``breaker`` 时行为与没有它完全一致）。这样每接一家供应商都不用
重写一遍重试，也不会因为升级 SDK 而突然开始变慢。

不做的事（都写在规格 §7 里了）：自动选模型、跨进程配额、供应商适配、
QPS 限流（auth 已做）、全局熔断。少做这几件，换来"每个判断只有一处"。
"""

from __future__ import annotations

from .errors import (
    BreakerOpenError,
    ModelGatewayError,
    ModelRouteNotFoundError,
    ModelScopeForbiddenError,
    QuotaExceededError,
    RetryExhaustedError,
    StreamInterruptedError,
)
from .provider import GatewayProvider
from .quota import (
    MemoryQuotaLedger,
    QuotaGrant,
    QuotaLedger,
    QuotaLimit,
    QuotaPolicy,
    StaticQuotaPolicy,
    check_quota,
    grant_with,
    record_usage,
)
from .resilience import (
    BreakerPolicy,
    BreakerState,
    BreakerStore,
    MemoryBreakerStore,
    RetryPolicy,
)
from .service import ModelGateway, ModelRoute, QuotaSnapshot

__all__ = (
    "check_quota",
    "record_usage",
    "BreakerOpenError",
    "BreakerPolicy",
    "BreakerState",
    "BreakerStore",
    "GatewayProvider",
    "MemoryBreakerStore",
    "MemoryQuotaLedger",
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
    "RetryExhaustedError",
    "RetryPolicy",
    "StaticQuotaPolicy",
    "StreamInterruptedError",
    "grant_with",
)
