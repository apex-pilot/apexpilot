"""租户服务：解析 → 校验存在与状态 → 落到请求上下文。

这一层**只负责「当前请求属于哪个租户」**，不猜业务怎么存。跨租户越权判定留在
``kernel.policy_rules`` 的 ``TenantMatch``：那是策略问题（允许/拒绝），
这里是上下文问题（是谁）。混在一起会得到「中间件里写业务规则」的结局——
每条新接口都要改中间件。

``required`` 是显式开关而不是隐式默认：单租户部署不需要租户头，
硬性要求会让它平白多一个必填参数；多租户部署忘了要求，则是**静默串租户**。
所以没有「安全的默认值」可选，只能让部署方明确声明。
"""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from typing import Protocol

from ...kernel.policy import Principal
from .errors import TenantRequiredError, TenantSuspendedError, TenantUnknownError
from .models import TENANT_KEY, ResolvedTenant, Tenant, TenantStatus, TenantTopology
from .resolver import TenantResolver

__all__ = (
    "MemoryTenantStore",
    "TenantService",
    "TenantStore",
    "ensure_active",
    "prefix_for",
    "scope_for",
)


class TenantStore(Protocol):
    """租户目录。生产上通常是数据库表，这里只留读写两个动作。"""

    def get(self, tenant_id: str) -> Tenant | None: ...

    def save(self, tenant: Tenant) -> Tenant: ...

    def list(self) -> tuple[Tenant, ...]: ...


class MemoryTenantStore:
    """单机内存目录。够给嵌入式形态与测试用，多实例部署换实现。"""

    __slots__ = ("_lock", "_tenants")

    def __init__(self, tenants: Sequence[Tenant] = ()) -> None:
        self._tenants: dict[str, Tenant] = {tenant.tenant_id: tenant for tenant in tenants}
        self._lock = threading.Lock()

    def get(self, tenant_id: str) -> Tenant | None:
        with self._lock:
            return self._tenants.get(tenant_id)

    def save(self, tenant: Tenant) -> Tenant:
        with self._lock:
            self._tenants[tenant.tenant_id] = tenant
        return tenant

    def list(self) -> tuple[Tenant, ...]:
        with self._lock:
            return tuple(sorted(self._tenants.values(), key=lambda item: item.tenant_id))

    def __len__(self) -> int:
        with self._lock:
            return len(self._tenants)


def prefix_for(topology: TenantTopology, tenant: Tenant) -> str:
    """存储键前缀。``isolated`` 才有前缀；``shared`` 靠业务表列过滤。"""
    if topology is TenantTopology.ISOLATED:
        return f"{tenant.tenant_id}/"
    return ""


def scope_for(tenant: Tenant):
    """记忆分域键。``shared`` 拓扑下仍返回租户域——
    「共用存储」不等于「共用记忆域」，把两者绑一起会让共享拓扑失去隔离。"""
    return tenant.scope()


def ensure_active(tenant: Tenant) -> Tenant:
    """只有 ``ACTIVE`` 能接入请求。停用/归档都拒绝，不做「只读放行」。"""
    if not tenant.is_active:
        raise TenantSuspendedError(tenant.tenant_id, tenant.status.value)
    return tenant


class TenantService:
    """租户上下文入口。

    :param required: 解析不出租户时是否拒绝。多租户部署必须开。
    :param topology: ``isolated`` 时 :meth:`prefix_for` 给出物理隔离前缀，
        ``shared`` 时返回空串（靠业务表的 ``tenant_id`` 列）。
    """

    __slots__ = ("_required", "_resolver", "_store", "_topology")

    def __init__(
        self,
        store: TenantStore | None = None,
        *,
        resolver: TenantResolver | None = None,
        required: bool = True,
        topology: TenantTopology | str = TenantTopology.ISOLATED,
    ) -> None:
        self._store: TenantStore = store if store is not None else MemoryTenantStore()
        self._resolver = resolver if resolver is not None else TenantResolver()
        self._required = bool(required)
        self._topology = TenantTopology(topology)

    # ------------------------------------------------------------------ 属性
    @property
    def required(self) -> bool:
        return self._required

    @property
    def topology(self) -> TenantTopology:
        return self._topology

    @property
    def header_name(self) -> str:
        """租户请求头名。中间件据此从 ASGI scope 取值。"""
        return self._resolver.header_name

    @property
    def resolver(self) -> TenantResolver:
        return self._resolver

    # ------------------------------------------------------------------ 目录
    def register(self, tenant: Tenant) -> Tenant:
        """登记/更新一个租户。"""
        return self._store.save(tenant)

    def get(self, tenant_id: str) -> Tenant | None:
        return self._store.get(tenant_id.strip())

    def tenants(self) -> tuple[Tenant, ...]:
        return self._store.list()

    def suspend(self, tenant_id: str, status: TenantStatus = TenantStatus.SUSPENDED) -> Tenant:
        """停用租户。不删记录：删了之后历史数据的归属就无从解释。"""
        tenant = self._store.get(tenant_id.strip())
        if tenant is None:
            raise TenantUnknownError(f"租户 {tenant_id!r} 不存在，无法变更状态")
        updated = Tenant(
            tenant_id=tenant.tenant_id,
            name=tenant.name,
            plan=tenant.plan,
            status=status,
            limits=tenant.limits,
        )
        return self._store.save(updated)

    # ------------------------------------------------------------------ 解析
    def try_resolve(
        self,
        *,
        principal: Principal | None = None,
        headers: Mapping[str, str] | None = None,
        host: str = "",
    ) -> Tenant | None:
        """解析并校验，但**不因缺租户报错**。给「匿名也能用」的接口。"""
        resolved = self._resolver.resolve(principal=principal, headers=headers, host=host)
        if resolved is None:
            return None
        return self._load(resolved)

    def resolve(
        self,
        *,
        principal: Principal | None = None,
        headers: Mapping[str, str] | None = None,
        host: str = "",
    ) -> Tenant:
        """解析并校验。解析不出且 ``required`` 时抛 :class:`TenantRequiredError`。"""
        tenant = self.try_resolve(principal=principal, headers=headers, host=host)
        if tenant is not None:
            return tenant
        if self._required:
            raise TenantRequiredError(
                "请求没有租户上下文：凭证里没有 tenant_id，"
                f"也没有 {self.header_name!r} 请求头"
            )
        # 不 required 也没有租户：返回一个「空租户」比返回 None 更需要调用方判断，
        # 所以这里仍然报错——要么调用方用 try_resolve 明确接受匿名，要么就是配错了。
        raise TenantRequiredError("当前接口没有租户上下文，调用方应使用 try_resolve()")

    def _load(self, resolved: ResolvedTenant) -> Tenant:
        tenant = self._store.get(resolved.tenant_id)
        if tenant is None:
            # 不回退到 default：静默回退等于把「写错租户」变成「读写别家数据」
            raise TenantUnknownError(
                f"租户 {resolved.tenant_id!r} 不存在（来源：{resolved.source}）"
            )
        return ensure_active(tenant)

    # ------------------------------------------------------------------ 上下文
    def attach(
        self,
        state: dict[str, object],
        *,
        principal: Principal | None = None,
        headers: Mapping[str, str] | None = None,
        host: str = "",
    ) -> Tenant | None:
        """解析结果写进 ``scope.state``。返回 ``None`` 表示不带租户（且不 required）。

        只写成功解析的值：写一个空字符串会让下游 ``state.get(TENANT_KEY)``
        得到「有值但为空」，比完全没有更难排查。
        """
        tenant = self.try_resolve(principal=principal, headers=headers, host=host)
        if tenant is not None:
            state[TENANT_KEY] = tenant.tenant_id
            return tenant
        if self._required:
            raise TenantRequiredError(
                "请求没有租户上下文：凭证里没有 tenant_id，"
                f"也没有 {self.header_name!r} 请求头"
            )
        return None

    # ------------------------------------------------------------------ 隔离
    def scope_for(self, tenant: Tenant):
        return scope_for(tenant)

    def prefix_for(self, tenant: Tenant) -> str:
        return prefix_for(self._topology, tenant)

    def stats(self) -> dict[str, object]:
        """目录概况。管理端「租户」页直接读它。"""
        tenants = self._store.list()
        by_status: dict[str, int] = {}
        for tenant in tenants:
            by_status[tenant.status.value] = by_status.get(tenant.status.value, 0) + 1
        return {
            "total": len(tenants),
            "by_status": by_status,
            "topology": self._topology.value,
            "required": self._required,
            "header": self.header_name,
        }

    def __repr__(self) -> str:
        return (
            f"TenantService(topology={self._topology.value!r}, "
            f"required={self._required}, tenants={len(self._store.list())})"
        )
