"""RBAC / ABAC 判定（Q-17）的契约。

三条门禁断言（裁决 §Q-17）各占一组，其余是把「容易写错但静默」的边界钉住：

1. 缺 capability → ``insufficient_capability``，且**理由里不出现资源 id**（403 不能变成
   存在性探测接口）；
2. 角色源 / 策略源不可用 → ``policy_unavailable``（fail-closed，且与「没权限」可区分）；
3. 角色继承成环 → 装配期报错，不静默截断。
"""

from __future__ import annotations

from typing import Any, Sequence

import pytest

from apexpilot.kernel import (
    Action,
    Effect,
    InsufficientCapabilityError,
    MemoryPolicyStore,
    MemoryRoleStore,
    PolicyEngine,
    PolicyUnavailableError,
    Principal,
    RbacEngine,
    RbacPolicy,
    Role,
    assert_no_cycles,
    capability_matches,
)


# ---------------------------------------------------------------------- 工具
def principal(
    subject: str = "alice",
    tenant: str | None = "acme",
    scopes: Sequence[str] = ("chat",),
    *,
    anonymous: bool = False,
) -> Principal:
    return Principal(
        subject_id=subject,
        tenant_id=tenant,
        scopes=frozenset(scopes),
        is_anonymous=anonymous,
    )


def action(resource: str = "doc", verb: str = "read", **context: Any) -> Action:
    return Action(resource=resource, verb=verb, context=context)


def store_with_roles() -> MemoryRoleStore:
    """viewer ← editor ← admin 单链继承。"""
    store = MemoryRoleStore()
    store.add_role(Role("viewer", frozenset({"doc:read"})))
    store.add_role(Role("editor", frozenset({"doc:write"}), inherits="viewer"))
    store.add_role(Role("admin", frozenset({"doc:delete", "user:*"}), inherits="editor"))
    return store


# ---------------------------------------------------------------------- 门禁 1
def test_missing_capability_is_denied_without_leaking_resource() -> None:
    store = store_with_roles()
    store.assign("alice", "acme", "viewer")
    engine = RbacEngine(store)

    decision = engine.check(principal(), action("doc", "delete"))

    assert decision.effect is Effect.DENY
    assert decision.reason_code == "insufficient_capability"
    # 理由里只有 capability，绝不能出现资源 id / 资源是否存在的信息
    assert decision.reason == "doc:delete"


def test_missing_capability_raises_with_stable_code() -> None:
    store = store_with_roles()
    store.assign("alice", "acme", "viewer")
    engine = RbacEngine(store)

    with pytest.raises(InsufficientCapabilityError) as info:
        engine.require(principal(), action("doc", "delete"))

    assert info.value.code == "insufficient_capability"
    assert "doc:delete" in str(info.value)
    # 同时是 PermissionError：宿主习惯写法也能拦住
    assert isinstance(info.value, PermissionError)


# ---------------------------------------------------------------------- 门禁 2
class BrokenRoleStore:
    def role(self, name: str) -> Any:  # pragma: no cover - 不会走到
        raise RuntimeError("角色库连不上")

    def roles_of(self, subject_id: str, tenant_id: str) -> Sequence[str]:
        raise RuntimeError("角色库连不上")


class BrokenPolicyStore:
    def policies_for(self, tenant_id: str) -> Sequence[RbacPolicy]:
        raise RuntimeError("策略库连不上")


def test_broken_role_store_fails_closed_with_distinguishable_code() -> None:
    engine = RbacEngine(BrokenRoleStore())  # type: ignore[arg-type]

    decision = engine.check(principal(), action())

    assert decision.effect is Effect.DENY
    # 关键：不是 insufficient_capability —— 存储故障被当成"用户没权限"会把排查带偏
    assert decision.reason_code == "policy_unavailable"
    assert "角色库连不上" in decision.reason


def test_broken_policy_store_fails_closed() -> None:
    store = store_with_roles()
    store.assign("alice", "acme", "viewer")
    engine = RbacEngine(store, BrokenPolicyStore())  # type: ignore[arg-type]

    decision = engine.check(principal(), action())

    assert decision.effect is Effect.DENY
    assert decision.reason_code == "policy_unavailable"


def test_policy_unavailable_raises_its_own_error() -> None:
    engine = RbacEngine(BrokenRoleStore())  # type: ignore[arg-type]

    with pytest.raises(PolicyUnavailableError) as info:
        engine.require(principal(), action())

    assert info.value.code == "policy_unavailable"


# ---------------------------------------------------------------------- 门禁 3
def test_role_inheritance_cycle_is_rejected_at_assembly_time() -> None:
    """宿主一次从库里读出一批角色时，`a → b → a` 这种数据必须当场拒绝。

    注意 `MemoryRoleStore.add_role` 逐条装配时天然无环（父必须先存在），所以环只可能
    来自"批量加载已有数据"——这条路径由 `assert_no_cycles` 守。
    """
    with pytest.raises(ValueError, match="成环"):
        assert_no_cycles(
            [
                Role("a", frozenset({"doc:read"}), inherits="b"),
                Role("b", frozenset({"doc:write"}), inherits="a"),
            ]
        )


def test_assert_no_cycles_accepts_a_valid_chain() -> None:
    assert_no_cycles(
        [
            Role("viewer", frozenset({"doc:read"})),
            Role("editor", frozenset({"doc:write"}), inherits="viewer"),
            Role("admin", frozenset({"doc:delete"}), inherits="editor"),
        ]
    )


def test_inheritance_target_must_exist_first() -> None:
    store = MemoryRoleStore()
    with pytest.raises(ValueError, match="还没注册"):
        store.add_role(Role("editor", frozenset({"doc:write"}), inherits="viewer"))


# ---------------------------------------------------------------------- 继承
def test_inherited_capabilities_are_unioned() -> None:
    store = store_with_roles()
    store.assign("alice", "acme", "admin")
    engine = RbacEngine(store)

    assert engine.check(principal(), action("doc", "read")).effect is Effect.ALLOW  # 来自 viewer
    assert engine.check(principal(), action("doc", "write")).effect is Effect.ALLOW  # 来自 editor
    assert engine.check(principal(), action("doc", "delete")).effect is Effect.ALLOW  # 自己
    assert store.capabilities_of("alice", "acme") == frozenset(
        {"doc:read", "doc:write", "doc:delete", "user:*"}
    )


def test_revoked_role_takes_effect_immediately() -> None:
    store = store_with_roles()
    store.assign("alice", "acme", "editor")
    engine = RbacEngine(store)
    assert engine.check(principal(), action("doc", "write")).allowed

    store.revoke("alice", "acme", "editor")

    assert engine.check(principal(), action("doc", "write")).effect is Effect.DENY


# ---------------------------------------------------------------------- 租户隔离
def test_roles_are_tenant_scoped() -> None:
    store = store_with_roles()
    store.assign("alice", "acme", "viewer")
    engine = RbacEngine(store)

    assert engine.check(principal(tenant="acme"), action()).allowed
    # 同一个 subject 在别的租户里没有任何角色
    assert engine.check(principal(tenant="globex"), action()).effect is Effect.DENY


def test_assign_rejects_cross_tenant_role() -> None:
    store = MemoryRoleStore()
    store.add_role(Role("acme-only", frozenset({"doc:read"}), tenant_id="acme"))

    with pytest.raises(ValueError, match="不能分配给租户"):
        store.assign("bob", "globex", "acme-only")


def test_assign_rejects_unknown_role() -> None:
    store = store_with_roles()
    with pytest.raises(ValueError, match="未知角色"):
        store.assign("bob", "acme", "viewr")  # 拼错 = 静默没授权，不如直接报错


def test_duplicate_role_is_rejected() -> None:
    store = store_with_roles()
    with pytest.raises(ValueError, match="角色重名"):
        store.add_role(Role("viewer", frozenset({"doc:read"})))


def test_anonymous_principal_is_always_denied() -> None:
    store = store_with_roles()
    store.assign("alice", "acme", "admin")
    engine = RbacEngine(store)

    decision = engine.check(principal(anonymous=True), action("doc", "read"))

    assert decision.effect is Effect.DENY
    assert "匿名" in decision.reason


# ---------------------------------------------------------------------- 通配
@pytest.mark.parametrize(
    ("pattern", "capability", "expected"),
    [
        ("doc:read", "doc:read", True),
        ("doc:read", "doc:write", False),
        ("doc:*", "doc:write", True),
        ("*:read", "doc:read", True),
        ("*", "anything:goes", True),
        ("doc", "doc:read", False),  # 缺冒号不匹配，避免拼错变成全放行
        ("doc*", "doc:read", False),  # 不做前缀通配
        ("docs:read", "doc:read", False),
    ],
)
def test_capability_matching(pattern: str, capability: str, expected: bool) -> None:
    assert capability_matches(pattern, capability) is expected


def test_wildcard_role_grants_other_resources() -> None:
    store = store_with_roles()
    store.assign("alice", "acme", "admin")
    engine = RbacEngine(store)

    assert engine.check(principal(), action("user", "invite")).allowed


def test_role_without_colon_is_rejected() -> None:
    with pytest.raises(ValueError, match="resource:action"):
        Role("broken", frozenset({"docread"}))


# ---------------------------------------------------------------------- ABAC
def test_no_policy_means_policy_layer_abstains() -> None:
    store = store_with_roles()
    store.assign("alice", "acme", "viewer")
    engine = RbacEngine(store, MemoryPolicyStore())

    decision = engine.check(principal(), action())

    assert decision.effect is Effect.ALLOW
    assert decision.policy_effect is Effect.ABSTAIN  # 三态里的第三态真的用到了


def test_deny_policy_overrides_role() -> None:
    store = store_with_roles()
    store.assign("alice", "acme", "admin")
    policies = MemoryPolicyStore()
    policies.add(RbacPolicy("no-deletes", effect="deny", capability="doc:delete"))
    engine = RbacEngine(store, policies)

    decision = engine.check(principal(), action("doc", "delete"))

    assert decision.effect is Effect.DENY
    assert decision.reason_code == "policy_denied"
    assert "no-deletes" in decision.matched


def test_owner_only_policy_blocks_other_peoples_resources() -> None:
    store = store_with_roles()
    store.assign("alice", "acme", "editor")
    policies = MemoryPolicyStore()
    policies.add(RbacPolicy("own-docs", capability="doc:write", owner_only=True))
    engine = RbacEngine(store, policies)

    assert engine.check(principal("alice"), action("doc", "write", owner="alice")).allowed
    blocked = engine.check(principal("alice"), action("doc", "write", owner="bob"))
    assert blocked.effect is Effect.DENY
    # 白名单语义：没命中允许策略 → policy_denied（不是 insufficient_capability）
    assert blocked.reason_code == "policy_denied"


def test_allow_policy_is_a_whitelist_not_a_default_allow() -> None:
    """写了 allow 策略却一条都不命中 → 拒。否则"只写几条 allow"会变成"其余全放行"。"""
    store = store_with_roles()
    store.assign("alice", "acme", "viewer")
    policies = MemoryPolicyStore()
    policies.add(RbacPolicy("prod-only", capability="doc:*", context_equals={"env": "prod"}))
    engine = RbacEngine(store, policies)

    assert engine.check(principal(), action("doc", "read", env="prod")).allowed
    assert engine.check(principal(), action("doc", "read", env="dev")).effect is Effect.DENY


def test_policy_requires_scope() -> None:
    store = store_with_roles()
    store.assign("alice", "acme", "editor")
    policies = MemoryPolicyStore()
    policies.add(RbacPolicy("needs-mfa", capability="doc:*", require_scopes=frozenset({"mfa"})))
    engine = RbacEngine(store, policies)

    assert engine.check(principal(scopes=("chat", "mfa")), action("doc", "write")).allowed
    assert engine.check(principal(scopes=("chat",)), action("doc", "write")).effect is Effect.DENY


def test_policy_scoped_to_other_tenant_does_not_apply() -> None:
    store = store_with_roles()
    store.assign("alice", "acme", "viewer")
    policies = MemoryPolicyStore()
    policies.add(
        RbacPolicy("globex-only", effect="deny", capability="doc:read", tenants=("globex",))
    )
    engine = RbacEngine(store, policies)

    assert engine.check(principal(tenant="acme"), action()).allowed


def test_duplicate_policy_is_rejected() -> None:
    policies = MemoryPolicyStore()
    policies.add(RbacPolicy("p1", capability="doc:read"))
    with pytest.raises(ValueError, match="策略重名"):
        policies.add(RbacPolicy("p1", capability="doc:write"))


# ---------------------------------------------------------------------- 组合
def test_as_rule_plugs_into_policy_engine() -> None:
    """RBAC 挂进 PolicyEngine 后变成「既要有 scope 又要有 capability」。"""
    store = store_with_roles()
    store.assign("alice", "acme", "viewer")
    engine = PolicyEngine("app")
    engine.add_rule(RbacEngine(store).as_rule())

    ok = engine.evaluate(principal(), action("doc", "read"))
    assert ok.allowed, ok.reason

    denied = engine.evaluate(principal(), action("doc", "write"))
    assert not denied.allowed
    assert "insufficient_capability" in denied.reason


def test_decision_is_truthy_when_allowed() -> None:
    store = store_with_roles()
    store.assign("alice", "acme", "viewer")

    assert RbacEngine(store).check(principal(), action()) is not None
    assert bool(RbacEngine(store).check(principal(), action())) is True
    assert bool(RbacEngine(store).check(principal(), action("doc", "delete"))) is False
