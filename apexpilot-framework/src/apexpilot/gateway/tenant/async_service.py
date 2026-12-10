"""租户上下文（异步）：与 :class:`TenantService` 同语义，只把目录访问换成 ``await``。

宿主的租户目录在关系库里（异步驱动），而解析之后要做的事——「这个租户存不存在、是不是
被停用了」——每个请求都要问一次，阻塞不得。同步版留给单机/嵌入式场景，两者共用
``resolver`` 的解析优先级与 ``ensure_active`` / ``prefix_for`` 这些判定，不会给出两种答案。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol

from ...kernel.policy import Principal
from .errors import TenantRequiredError, TenantUnknownError
from .models import TENANT_KEY, ResolvedTenant, Tenant, TenantStatus, TenantTopology
from .resolver import TenantResolver
from .service import ensure_active, prefix_for, scope_for

__all__ = ("AsyncMemoryTenantStore", "AsyncTenantService", "AsyncTenantStore")


class AsyncTenantStore(Protocol):
    """租户目录（异步）。宿主的实现通常是一条按主键查的关系库查询。"""

    async def get(self, tenant_id: str) -> Tenant | None: ...

    async def save(self, tenant: Tenant) -> Tenant: ...

    async def list(self) -> tuple[Tenant, ...]: ...


class AsyncMemoryTenantStore:
    """单机内存目录（异步）。给测试与单进程部署用。"""

    __slots__ = ("_tenants",)

    def __init__(self, tenants: Sequence[Tenant] = ()) -> None:
        self._tenants: dict[str, Tenant] = {}
        for tenant in tenants:
            self._tenants[tenant.tenant_id] = tenant

    async def get(self, tenant_id: str) -> Tenant | None:
        return self._tenants.get(tenant_id)

    async def save(self, tenant: Tenant) -> Tenant:
        self._tenants[tenant.tenant_id] = tenant
        return tenant

    async def list(self) -> tuple[Tenant, ...]:
        return tuple(self._tenants.values())

    def __len__(self) -> int:
        return len(self._tenants)


class AsyncTenantService:
    """租户上下文入口（异步）。

    :param required: 解析不出租户时是否拒绝。多租户部署必须开。
    :param topology: ``isolated`` 时 :meth:`prefix_for` 给出物理隔离前缀，
        ``shared`` 时返回空串（靠业务表的 ``tenant_id`` 列）。
    """

    __slots__ = ("_required", "_resolver", "_store", "_topology")

    def __init__(
        self,
        store: AsyncTenantStore | None = None,
        *,
        resolver: TenantResolver | None = None,
        required: bool = True,
        topology: TenantTopology | str = TenantTopology.ISOLATED,
    ) -> None:
        self._store: AsyncTenantStore = (
            store if store is not None else AsyncMemoryTenantStore()
        )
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
        return self._resolver.header_name

    @property
    def resolver(self) -> TenantResolver:
        return self._resolver

    # ------------------------------------------------------------------ 目录
    async def register(self, tenant: Tenant) -> Tenant:
        return await self._store.save(tenant)

    async def get(self, tenant_id: str) -> Tenant | None:
        return await self._store.get(tenant_id.strip())

    async def tenants(self) -> tuple[Tenant, ...]:
        return await self._store.list()

    async def suspend(
        self, tenant_id: str, status: TenantStatus = TenantStatus.SUSPENDED
    ) -> Tenant:
        """停用租户。不删记录：删了之后历史数据的归属就无从解释。"""
        tenant = await self._store.get(tenant_id.strip())
        if tenant is None:
            raise TenantUnknownError(f"租户 {tenant_id!r} 不存在，无法变更状态")
        updated = Tenant(
            tenant_id=tenant.tenant_id,
            name=tenant.name,
            plan=tenant.plan,
            status=status,
            limits=tenant.limits,
        )
        return await self._store.save(updated)

    # ------------------------------------------------------------------ 解析
    async def try_resolve(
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
        return await self._load(resolved)

    async def resolve(
        self,
        *,
        principal: Principal | None = None,
        headers: Mapping[str, str] | None = None,
        host: str = "",
    ) -> Tenant:
        """解析并校验。解析不出且 ``required`` 时抛 :class:`TenantRequiredError`。"""
        tenant = await self.try_resolve(principal=principal, headers=headers, host=host)
        if tenant is not None:
            return tenant
        if self._required:
            raise TenantRequiredError(
                "请求没有租户上下文：凭证里没有 tenant_id，"
                f"也没有 {self.header_name!r} 请求头"
            )
        raise TenantRequiredError("当前接口没有租户上下文，调用方应使用 try_resolve()")

    async def attach(
        self,
        state: dict[str, object],
        *,
        principal: Principal | None = None,
        headers: Mapping[str, str] | None = None,
        host: str = "",
    ) -> Tenant | None:
        """解析结果写进 ``scope.state``。``None`` 表示不带租户（且不 required）。

        只写成功解析的值：写空字符串会让下游 ``state.get(TENANT_KEY)`` 得到
        「有值但为空」，比完全没有更难排查。
        """
        tenant = await self.try_resolve(principal=principal, headers=headers, host=host)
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

    async def stats(self) -> dict[str, object]:
        """目录概况。管理端「租户」页直接读它。"""
        tenants = await self._store.list()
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
            f"AsyncTenantService(topology={self._topology.value!r}, "
            f"required={self._required})"
        )

    # ------------------------------------------------------------------ 内部
    async def _load(self, resolved: ResolvedTenant) -> Tenant:
        tenant = await self._store.get(resolved.tenant_id)
        if tenant is None:
            # 不回退到 default：静默回退等于把「写错租户」变成「读写别家数据」
            raise TenantUnknownError(
                f"租户 {resolved.tenant_id!r} 不存在（来源：{resolved.source}）"
            )
        return ensure_active(tenant)
