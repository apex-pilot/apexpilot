"""租户上下文的异步版：与同步版同一套判定，只把目录访问换成 ``await``。

要让两份实现分开跑而结论一致，最容易分叉的是三处：解析优先级、状态校验、隔离前缀。
这里逐条对拍，另外补两条只有异步才会踩的：未知租户不能静默回落、停用后立刻被拒。
"""

from __future__ import annotations

import asyncio

import pytest

from apexpilot.gateway.tenant import (
    TENANT_KEY,
    AsyncMemoryTenantStore,
    AsyncTenantService,
    Tenant,
    TenantMismatchError,
    TenantRequiredError,
    TenantResolver,
    TenantStatus,
    TenantSuspendedError,
    TenantTopology,
    TenantUnknownError,
)
from apexpilot.kernel.policy import Principal


def _run(coro):
    return asyncio.run(coro)


ACME = Tenant(tenant_id="acme", name="Acme")
BETA = Tenant(tenant_id="beta", name="Beta")


def _service(*tenants: Tenant, **kwargs) -> AsyncTenantService:
    return AsyncTenantService(store=AsyncMemoryTenantStore(tenants or (ACME,)), **kwargs)


def test_凭证里的租户优先于请求头():
    service = _service(BETA)

    async def go():
        return await service.resolve(
            principal=Principal(subject_id="u1", tenant_id="beta"),
            headers={"x-tenant-id": "beta"},
        )

    assert _run(go()).tenant_id == "beta"


def test_请求头与凭证冲突直接拒绝():
    """采信任何一方都是错的：采信凭证等于忽略一次越权尝试，采信请求头等于制造越权。"""
    service = _service(ACME, BETA)

    async def go():
        await service.try_resolve(
            principal=Principal(subject_id="u1", tenant_id="acme"),
            headers={"x-tenant-id": "beta"},
        )

    with pytest.raises(TenantMismatchError):
        _run(go())


def test_只有请求头时按请求头解析():
    service = _service(BETA)

    async def go():
        return await service.resolve(headers={"x-tenant-id": "beta"})

    assert _run(go()).tenant_id == "beta"


def test_关掉请求头解析后一律以凭证为准():
    service = _service(ACME, resolver=TenantResolver(allow_header=False))

    async def go():
        await service.resolve(headers={"x-tenant-id": "beta"})

    with pytest.raises(TenantRequiredError):
        _run(go())


def test_目录里没有的租户报未知而不是回落到默认():
    """静默回落等于把「写错租户」变成「读写别家数据」。"""
    service = _service(ACME)

    async def go():
        await service.try_resolve(headers={"x-tenant-id": "ghost"})

    with pytest.raises(TenantUnknownError):
        _run(go())


def test_停用的租户拒绝接入():
    service = _service(Tenant(tenant_id="beta", status=TenantStatus.SUSPENDED))

    async def go():
        await service.try_resolve(headers={"x-tenant-id": "beta"})

    with pytest.raises(TenantSuspendedError):
        _run(go())


def test_停用之后再解析立刻被拒():
    service = _service(BETA)

    async def go():
        await service.suspend("beta")
        return await service.try_resolve(headers={"x-tenant-id": "beta"})

    with pytest.raises(TenantSuspendedError):
        _run(go())


def test_不要求租户时匿名请求拿到空值():
    service = _service(required=False)

    async def go():
        return await service.try_resolve(headers={})

    assert _run(go()) is None


def test_不要求租户时直接调_resolve_仍报错():
    """``required=False`` 是让调用方用 try_resolve 明确接受匿名，不是让 resolve 变宽松。"""
    service = _service(required=False)

    async def go():
        await service.resolve(headers={})

    with pytest.raises(TenantRequiredError):
        _run(go())


def test_attach_只写成功解析的值():
    service = _service(ACME)
    state: dict[str, object] = {}

    _run(service.attach(state, headers={"x-tenant-id": "acme"}))
    assert state[TENANT_KEY] == "acme"

    anon: dict[str, object] = {}
    _run(_service(required=False).attach(anon, headers={}))
    assert TENANT_KEY not in anon


def test_隔离前缀按拓扑分流():
    isolated = _service(ACME, topology=TenantTopology.ISOLATED)
    shared = _service(ACME, topology=TenantTopology.SHARED)

    assert isolated.prefix_for(ACME) == "acme/"
    assert shared.prefix_for(ACME) == ""
    # 共用存储不等于共用记忆域
    assert shared.scope_for(ACME) is not None


def test_目录概况(tmp_path):
    service = _service(ACME, Tenant(tenant_id="beta", status=TenantStatus.SUSPENDED))

    async def go():
        return await service.stats()

    stats = _run(go())
    assert stats["total"] == 2
    assert stats["by_status"] == {"active": 1, "suspended": 1}
    assert stats["header"] == "x-tenant-id"
