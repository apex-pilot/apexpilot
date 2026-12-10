"""多租户接入层：租户解析、目录、隔离前缀。

三件事收在一处，因为它们在实现上必须用同一套口径：

- **解析**（:class:`TenantResolver`）：凭证 claim > 请求头 > 域名 > 默认值；
- **目录**（:class:`TenantStore`）：这个租户存在吗、还在服务吗；
- **隔离**（:meth:`TenantService.scope_for` / :meth:`~TenantService.prefix_for`）：
  记忆分域与存储前缀。

与 ``kernel.policy_rules.TenantMatch`` 的分工：那边判「允不允许跨租户访问」，
这边只回答「当前请求是哪个租户」。判定混进上下文的后果是每条新接口都要改中间件。
"""

from __future__ import annotations

from .async_service import AsyncMemoryTenantStore, AsyncTenantService, AsyncTenantStore
from .errors import (
    TenantError,
    TenantMismatchError,
    TenantRequiredError,
    TenantSuspendedError,
    TenantUnknownError,
)
from .models import (
    TENANT_KEY,
    ResolvedTenant,
    Tenant,
    TenantStatus,
    TenantTopology,
)
from .resolver import DEFAULT_HEADER, TenantResolver
from .service import MemoryTenantStore, TenantService, TenantStore

__all__ = (
    "AsyncMemoryTenantStore",
    "AsyncTenantService",
    "AsyncTenantStore",
    "DEFAULT_HEADER",
    "MemoryTenantStore",
    "ResolvedTenant",
    "TENANT_KEY",
    "Tenant",
    "TenantError",
    "TenantMismatchError",
    "TenantRequiredError",
    "TenantResolver",
    "TenantService",
    "TenantStatus",
    "TenantStore",
    "TenantSuspendedError",
    "TenantTopology",
    "TenantUnknownError",
)
