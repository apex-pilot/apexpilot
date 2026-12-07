"""多租户的数据模型：租户、状态、拓扑。

为什么 ``status`` 和 ``plan`` 是两个字段而不是一个：停用是**运营动作**（欠费、违规），
套餐是**计费属性**。合成一个字段之后，「停用一个企业版租户」就只能改成某个套餐名，
而报表会把它算进套餐分布里。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Mapping

from ...kernel.memory import MemoryScope

__all__ = ("ResolvedTenant", "TENANT_KEY", "Tenant", "TenantStatus", "TenantTopology")

#: scope.state 里放「当前租户」的键。
#:
#: 定义在网关层而不是适配层：适配层的中间件与业务代码都读它，
#: 键写错时表现是「租户上下文为空」——不会报错，只会静静地把所有租户当同一个。
TENANT_KEY = "apexpilot.tenant_id"


class TenantStatus(StrEnum):
    """租户状态。只有 ``ACTIVE`` 能接入请求。"""

    ACTIVE = "active"
    SUSPENDED = "suspended"
    ARCHIVED = "archived"


class TenantTopology(StrEnum):
    """Q-12 的两种隔离拓扑。"""

    ISOLATED = "isolated"
    """一租户一份存储/记忆域。跨租户串数据在物理上不可能。"""

    SHARED = "shared"
    """共用存储，业务表带 ``tenant_id`` 列。成本低，但每条查询都必须带过滤条件。"""


@dataclass(frozen=True)
class Tenant:
    """一个租户。

    ``limits`` 是**资源配额**（如 ``{"requests_per_minute": 600}``），与限流层
    ``RateRule`` 的额度是两件事：这里声明「这个租户买了多少」，限流层决定
    「怎么切分到路由」。合并会让「调某条路由的额度」变成改客户合同。
    """

    tenant_id: str
    name: str = ""
    plan: str = "default"
    status: TenantStatus = TenantStatus.ACTIVE
    limits: Mapping[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.tenant_id, str) or not self.tenant_id.strip():
            raise ValueError(f"tenant_id 必须是非空字符串，当前为 {self.tenant_id!r}")
        object.__setattr__(self, "tenant_id", self.tenant_id.strip())
        object.__setattr__(self, "status", TenantStatus(self.status))
        object.__setattr__(self, "limits", dict(self.limits))

    @property
    def is_active(self) -> bool:
        """能否接入请求。``ARCHIVED`` 与 ``SUSPENDED`` 一样拒绝，但语义不同。"""
        return self.status is TenantStatus.ACTIVE

    def limit_for(self, resource: str) -> int | None:
        """该租户在某资源上的配额。``None`` 表示没声明（由调用方决定怎么处理）。"""
        return self.limits.get(resource)

    def scope(self) -> MemoryScope:
        """记忆/存储的分域键。``isolated`` 拓扑用它做物理隔离。"""
        return MemoryScope(type="tenant", id=self.tenant_id)


@dataclass(frozen=True)
class ResolvedTenant:
    """解析结果：租户 id **以及它是从哪来的**。

    来源必须留住：排障时「为什么请求落到了这个租户」是第一个问题，
    只回一个 id 就得把整条链路重放一遍。
    """

    tenant_id: str
    source: str
    """``token`` / ``header`` / ``host`` / ``default``。"""

    def __post_init__(self) -> None:
        if not isinstance(self.tenant_id, str) or not self.tenant_id.strip():
            raise ValueError(f"tenant_id 必须是非空字符串，当前为 {self.tenant_id!r}")
        object.__setattr__(self, "tenant_id", self.tenant_id.strip())
