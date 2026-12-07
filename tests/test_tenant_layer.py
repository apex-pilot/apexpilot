"""多租户接入层：（凭证 > 头 > 域名 > 默认）的优先级、状态校验与上下文落地。

四个必须钉住的判断点：

1. **请求头不能覆盖凭证**——能覆盖就是一行 header 换别家数据（权限提升）；
2. **未知租户不回退默认**——静默回退等于把「写错租户」变成「读写别家数据」；
3. **停用租户当场拒**——否则停用只是一个装饰性字段；
4. **上下文只写解析成功的值**——写空串会让下游看到「有值但为空」，比没有更难查。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from apexpilot.adapters.http import TenantContextMiddleware
from apexpilot.adapters.http.middleware import TENANT_KEY
from apexpilot.gateway.tenant import (
    MemoryTenantStore,
    Tenant,
    TenantMismatchError,
    TenantRequiredError,
    TenantResolver,
    TenantService,
    TenantStatus,
    TenantSuspendedError,
    TenantTopology,
    TenantUnknownError,
)
from apexpilot.kernel.policy import Principal


def _service(**kwargs: Any) -> TenantService:
    store = MemoryTenantStore(
        [
            Tenant(tenant_id="acme", name="Acme", plan="pro", limits={"requests": 600}),
            Tenant(tenant_id="globex", name="Globex"),
            Tenant(tenant_id="halted", name="Halted", status=TenantStatus.SUSPENDED),
        ]
    )
    return TenantService(store, **kwargs)


# ---------------------------------------------------------------- 解析优先级
def test_token_claim_wins_over_header() -> None:
    tenant = _service().resolve(
        principal=Principal(subject_id="u1", tenant_id="acme"),
        headers={"x-tenant-id": "acme"},
    )
    assert tenant.tenant_id == "acme"


def test_header_cannot_override_token() -> None:
    with pytest.raises(TenantMismatchError) as caught:
        _service().resolve(
            principal=Principal(subject_id="u1", tenant_id="acme"),
            headers={"x-tenant-id": "globex"},
        )
    assert caught.value.code == "tenant_mismatch"
    assert caught.value.token_tenant == "acme"
    assert caught.value.header_tenant == "globex"


def test_header_is_used_when_token_has_no_tenant() -> None:
    tenant = _service().resolve(
        principal=Principal(subject_id="platform"), headers={"x-tenant-id": "globex"}
    )
    assert tenant.tenant_id == "globex"


def test_header_can_be_disabled_entirely() -> None:
    service = _service(resolver=TenantResolver(allow_header=False))
    with pytest.raises(TenantRequiredError):
        service.resolve(principal=Principal(subject_id="u1"), headers={"x-tenant-id": "acme"})


def test_host_subdomain_only_when_trusted() -> None:
    trusted = _service(resolver=TenantResolver(trust_host=True))
    assert trusted.resolve(host="globex.example.com").tenant_id == "globex"

    # 默认不信任域名：反代配置一改，所有人会被解析到同一个租户
    with pytest.raises(TenantRequiredError):
        _service().resolve(host="globex.example.com")


def test_infrastructure_labels_and_ips_are_not_tenants() -> None:
    resolver = TenantResolver(trust_host=True)
    hosts = (
        "www.example.com",
        "api.example.com",
        "10.0.0.1",
        "localhost",
        "example.com",  # 裸域：首段只是域名主体，不是租户
        "acme.example.com:8080",  # 带端口：端口要剥掉，但租户仍然认得出
    )
    for host in hosts[:-1]:
        assert resolver.resolve(host=host) is None
    assert resolver.resolve(host=hosts[-1]).tenant_id == "acme"


def test_default_tenant_is_opt_in() -> None:
    service = _service(resolver=TenantResolver(default_tenant="acme"))
    assert service.resolve().tenant_id == "acme"


# ---------------------------------------------------------------- 目录与状态
def test_unknown_tenant_does_not_fall_back_to_default() -> None:
    service = _service(resolver=TenantResolver(default_tenant="acme"))
    with pytest.raises(TenantUnknownError):
        service.resolve(headers={"x-tenant-id": "no-such-tenant"})


def test_suspended_tenant_is_rejected() -> None:
    with pytest.raises(TenantSuspendedError) as caught:
        _service().resolve(headers={"x-tenant-id": "halted"})
    assert caught.value.tenant_status == "suspended"


def test_suspend_keeps_identity_fields() -> None:
    service = _service()
    updated = service.suspend("acme")
    assert updated.status is TenantStatus.SUSPENDED
    assert updated.plan == "pro"
    assert updated.limit_for("requests") == 600


def test_required_flag_controls_anonymous_access() -> None:
    strict = _service(required=True)
    with pytest.raises(TenantRequiredError):
        strict.resolve(principal=Principal(subject_id="u1"))

    lenient = _service(required=False)
    assert lenient.try_resolve(principal=Principal(subject_id="u1")) is None


# ---------------------------------------------------------------- 上下文与隔离
def test_attach_writes_tenant_key_only_on_success() -> None:
    state: dict[str, object] = {}
    service = _service()
    service.attach(state, headers={"x-tenant-id": "acme"})
    assert state[TENANT_KEY] == "acme"

    empty: dict[str, object] = {}
    _service(required=False).attach(empty, principal=Principal(subject_id="u1"))
    assert TENANT_KEY not in empty  # 不写空串


def test_topology_controls_storage_prefix() -> None:
    isolated = _service(topology=TenantTopology.ISOLATED)
    shared = _service(topology=TenantTopology.SHARED)
    tenant = isolated.get("acme")
    assert tenant is not None
    assert isolated.prefix_for(tenant) == "acme/"
    assert shared.prefix_for(tenant) == ""

    # 记忆域在两种拓扑下都按租户隔离：共用存储 != 共用记忆
    assert isolated.scope_for(tenant).type == "tenant"
    assert shared.scope_for(tenant).id == "acme"


def test_stats_reports_directory_shape() -> None:
    stats = _service().stats()
    assert stats["total"] == 3
    assert stats["by_status"] == {"active": 2, "suspended": 1}
    assert stats["topology"] == "isolated"
    assert stats["required"] is True


# ---------------------------------------------------------------- 中间件集成
class _Recorder:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def __call__(self, message: dict[str, Any]) -> None:
        self.messages.append(message)

    @property
    def status(self) -> int:
        return int(self.messages[0].get("status", 0))

    @property
    def body(self) -> bytes:
        return b"".join(
            msg.get("body", b"") for msg in self.messages if msg.get("type") == "http.response.body"
        )


def _scope(headers: dict[str, str], principal: Principal | None = None) -> dict[str, Any]:
    state: dict[str, Any] = {}
    if principal is not None:
        state["apexpilot.principal"] = principal
    return {
        "type": "http",
        "method": "GET",
        "path": "/api/x",
        "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()],
        "state": state,
    }


def _run(middleware: TenantContextMiddleware, scope: dict[str, Any]) -> tuple[int, bytes, dict]:
    recorder = _Recorder()
    reached: dict[str, Any] = {}

    async def call_next(inner_scope: dict[str, Any], receive: Any, send: Any) -> None:
        reached["tenant"] = inner_scope["state"].get(TENANT_KEY)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    asyncio.run(middleware.handle(scope, receive, recorder, call_next))
    return recorder.status, recorder.body, reached


def test_middleware_rejects_unknown_tenant_with_403() -> None:
    middleware = TenantContextMiddleware(service=_service())
    status, body, reached = _run(middleware, _scope({"x-tenant-id": "no-such-tenant"}))
    assert status == 403
    assert b"tenant_unknown" in body
    assert reached == {}  # 没有进入业务


def test_middleware_sets_tenant_on_success() -> None:
    middleware = TenantContextMiddleware(service=_service())
    status, _, reached = _run(middleware, _scope({"x-tenant-id": "acme"}))
    assert status == 200
    assert reached["tenant"] == "acme"


def test_middleware_rejects_header_that_conflicts_with_token() -> None:
    middleware = TenantContextMiddleware(service=_service())
    scope = _scope(
        {"x-tenant-id": "globex"}, principal=Principal(subject_id="u1", tenant_id="acme")
    )
    status, body, _ = _run(middleware, scope)
    assert status == 403
    assert b"tenant_mismatch" in body


def test_middleware_keeps_legacy_passthrough_when_no_service() -> None:
    """不传 service 的部署（网关已解析完）必须保持旧行为：只信 scope.state。"""
    middleware = TenantContextMiddleware(default_tenant="acme")
    status, _, reached = _run(middleware, _scope({}))
    assert status == 200
    assert reached["tenant"] == "acme"
