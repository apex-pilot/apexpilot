"""权限规则测试。逐条对应规格 §7 的 32 项。

最后一组是 R8 的静态门禁：扫源码看有没有裸 ``ctx.storage``。它拦不住「间接拿到」，
但把 Q-12 的承诺从文档里的一句话变成了可执行的检查。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from apexpilot.kernel import (
    AppContext,
    AppStateError,
    PolicyEngine,
    Settings,
    SettingsError,
)
from apexpilot.kernel.policy import Action, Principal
from apexpilot.kernel.policy_rules import (
    AllowAll,
    DenyAll,
    DenyAnonymous,
    RequireAnyScope,
    RequireScope,
    RequireTenant,
    TenantMatch,
)

ALICE = Principal("alice", tenant_id="acme", scopes=frozenset({"order:read", "chat"}))
BOB = Principal("bob", tenant_id="globex", scopes=frozenset({"order:read"}))
NO_TENANT = Principal("carol", scopes=frozenset({"order:read"}))
ANON = Principal("anon", is_anonymous=True)
ANON_WITH_SCOPE = Principal("x", scopes=frozenset({"order:read"}), is_anonymous=True)

READ_ACME = Action("order", "read", {"resource_tenant": "acme"})
READ_GLOBEX = Action("order", "read", {"resource_tenant": "globex"})
READ_NO_FIELD = Action("order", "read")


# ---------------------------------------------------------------- RequireScope


def test_require_scope_present() -> None:
    """#1"""
    assert RequireScope("order:read").evaluate(ALICE, READ_ACME).allowed is True


def test_require_scope_missing() -> None:
    """#2：理由里要有 scope 名，不能只说「无权限」。"""
    decision = RequireScope("order:write").evaluate(ALICE, READ_ACME)
    assert decision.allowed is False
    assert "order:write" in decision.reason


def test_require_scope_rejects_anonymous_even_with_scope() -> None:
    """#3：匿名主体即使 scopes 里有该 scope 也拒。"""
    decision = RequireScope("order:read").evaluate(ANON_WITH_SCOPE, READ_ACME)
    assert decision.allowed is False


def test_require_scope_rejects_bad_argument() -> None:
    with pytest.raises(ValueError):
        RequireScope("")


# ------------------------------------------------------------ RequireAnyScope


def test_require_any_scope_hits_one() -> None:
    """#4"""
    rule = RequireAnyScope("order:write", "order:read")
    assert rule.evaluate(ALICE, READ_ACME).allowed is True


def test_require_any_scope_hits_none() -> None:
    """#5"""
    rule = RequireAnyScope("order:write", "admin")
    assert rule.evaluate(ALICE, READ_ACME).allowed is False


def test_require_any_scope_empty_rejected() -> None:
    """#6：空集合等于「谁来都拒」，应该显式用 DenyAll。"""
    with pytest.raises(ValueError):
        RequireAnyScope()


# ------------------------------------------------------------- DenyAnonymous


def test_deny_anonymous() -> None:
    """#7"""
    assert DenyAnonymous().evaluate(ANON, READ_ACME).allowed is False


def test_deny_anonymous_passes_authenticated() -> None:
    """#8"""
    assert DenyAnonymous().evaluate(ALICE, READ_ACME).allowed is True


def test_deny_anonymous_not_fooled_by_subject_id() -> None:
    """#9：匿名主体带着非空 subject_id 也必须拒——不靠 id 判断。"""
    assert ANON_WITH_SCOPE.subject_id == "x"
    assert DenyAnonymous().evaluate(ANON_WITH_SCOPE, READ_ACME).allowed is False


# -------------------------------------------------------------- RequireTenant


def test_require_tenant_present() -> None:
    """#10"""
    assert RequireTenant().evaluate(ALICE, READ_ACME).allowed is True


def test_require_tenant_missing() -> None:
    """#11"""
    assert RequireTenant().evaluate(NO_TENANT, READ_ACME).allowed is False


# --------------------------------------------------------------- TenantMatch


def test_tenant_match_same() -> None:
    """#12"""
    assert TenantMatch().evaluate(ALICE, READ_ACME).allowed is True


def test_tenant_match_cross() -> None:
    """#13：理由里要同时出现两个租户 id，否则排查时得自己猜。"""
    decision = TenantMatch().evaluate(BOB, READ_ACME)
    assert decision.allowed is False
    assert "acme" in decision.reason and "globex" in decision.reason


def test_tenant_match_missing_field_is_rejected() -> None:
    """#14：context 缺归属字段时拒绝，不是放行。

    「调用方忘了填」与「确认它属于我」在数据上无法区分，fail-closed 是唯一安全方向。
    这条是整个规则集里最容易被写成 allow 的一处。
    """
    decision = TenantMatch().evaluate(ALICE, READ_NO_FIELD)
    assert decision.allowed is False
    assert "resource_tenant" in decision.reason, "理由要点名缺的是哪个字段"


def test_tenant_match_principal_without_tenant() -> None:
    """#15"""
    assert TenantMatch().evaluate(NO_TENANT, READ_ACME).allowed is False


def test_tenant_match_custom_field() -> None:
    """#16"""
    rule = TenantMatch(field="owner_tenant")
    assert rule.evaluate(ALICE, Action("doc", "read", {"owner_tenant": "acme"})).allowed is True
    assert rule.evaluate(ALICE, READ_ACME).allowed is False, "默认字段名不该被读到"


def test_tenant_match_rejects_none_value() -> None:
    """资源租户是 None 时也拒（不等于主体的非空租户）。"""
    action = Action("order", "read", {"resource_tenant": None})
    assert TenantMatch().evaluate(ALICE, action).allowed is False


# ------------------------------------------------------- AllowAll / DenyAll


def test_allow_all() -> None:
    """#17"""
    assert AllowAll().evaluate(ANON, READ_ACME).allowed is True


def test_deny_all() -> None:
    """#18"""
    assert DenyAll().evaluate(ALICE, READ_ACME).allowed is False


# ------------------------------------------------------------------ 组合


def test_engine_without_rules_is_fail_closed() -> None:
    """#19：fail-closed 语义不因新增 AllowAll 而改变。"""
    assert PolicyEngine("empty").evaluate(ALICE, READ_ACME).allowed is False


def test_engine_all_rules_pass() -> None:
    """#20"""
    engine = PolicyEngine("shop")
    for rule in (DenyAnonymous(), RequireScope("order:read"), TenantMatch()):
        engine.add_rule(rule)
    assert engine.evaluate(ALICE, READ_ACME).allowed is True


def test_engine_any_rule_rejects() -> None:
    """#21：三规则是「与」关系，中间一条拒就整体拒。"""
    engine = PolicyEngine("shop")
    for rule in (DenyAnonymous(), RequireScope("order:read"), TenantMatch()):
        engine.add_rule(rule)
    decision = engine.evaluate(BOB, READ_ACME)
    assert decision.allowed is False
    assert "tenant_match" in decision.reason or "跨租户" in decision.reason


def test_engine_rule_exception_is_rejection() -> None:
    """#22：规则自身的 bug 不能变成一次放行。"""

    class Exploding:
        name = "exploding"

        def evaluate(self, principal: Principal, action: Action):  # type: ignore[no-untyped-def]
            raise RuntimeError("boom")

    engine = PolicyEngine("shop")
    engine.add_rule(Exploding())
    decision = engine.evaluate(ALICE, READ_ACME)
    assert decision.allowed is False
    assert "boom" in decision.reason or "RuntimeError" in decision.reason


# ------------------------------------------------- Settings.isolation（R6）


def test_shared_requires_declaration() -> None:
    """#23：shared 下必须显式承认「租户隔离由我自己负责」。"""
    with pytest.raises(SettingsError) as excinfo:
        Settings(app_name="x", isolation="shared").validate()
    assert "tenant_isolation" in str(excinfo.value)


def test_shared_with_declaration_ok() -> None:
    """#24"""
    settings = Settings(
        app_name="x", isolation="shared", tenant_isolation="app_managed"
    ).validate()
    assert settings.isolation == "shared"


def test_isolated_with_declaration_rejected() -> None:
    """#25：isolated 下租户即 app 本身，声明 tenant_isolation 是矛盾配置。"""
    with pytest.raises(SettingsError) as excinfo:
        Settings(
            app_name="x", isolation="isolated", tenant_isolation="app_managed"
        ).validate()
    assert "isolated" in str(excinfo.value)


def test_unknown_isolation_rejected() -> None:
    """#26"""
    with pytest.raises(SettingsError):
        Settings(app_name="x", isolation="galaxy").validate()


def test_shared_with_wrong_declaration_rejected() -> None:
    with pytest.raises(SettingsError):
        Settings(app_name="x", isolation="shared", tenant_isolation="db_rls").validate()


# --------------------------------------------------- AppContext.tenant_key（R7）


def test_tenant_key_isolated() -> None:
    """#27：isolated 下不传 principal 也能取。"""
    ctx = AppContext(app_id="app-1", settings=Settings(app_name="x"))
    assert ctx.isolation == "isolated"
    assert ctx.tenant_key() == "app-1"
    assert ctx.tenant_key(ALICE) == "app-1", "isolated 下主体租户不参与分域"


def test_tenant_key_shared() -> None:
    """#28"""
    ctx = AppContext(
        app_id="app-2",
        settings=Settings(app_name="y", isolation="shared", tenant_isolation="app_managed"),
    )
    assert ctx.isolation == "shared"
    assert ctx.tenant_key(ALICE) == "acme"
    assert ctx.tenant_key(BOB) == "globex"


def test_tenant_key_shared_without_principal() -> None:
    """#29：shared 下不返回空串——空串会变成一张所有租户共享的表。"""
    ctx = AppContext(
        app_id="app-2",
        settings=Settings(app_name="y", isolation="shared", tenant_isolation="app_managed"),
    )
    with pytest.raises(AppStateError):
        ctx.tenant_key()


def test_tenant_key_shared_principal_without_tenant() -> None:
    """#30"""
    ctx = AppContext(
        app_id="app-2",
        settings=Settings(app_name="y", isolation="shared", tenant_isolation="app_managed"),
    )
    with pytest.raises(AppStateError):
        ctx.tenant_key(NO_TENANT)


def test_ctx_isolation_matches_settings() -> None:
    """#31"""
    settings = Settings(app_name="x", isolation="shared", tenant_isolation="app_managed")
    ctx = AppContext(app_id="a", settings=settings)
    assert ctx.isolation == settings.isolation


# ------------------------------------------------------- R8：裸 ctx.storage 门禁

#: 允许直接碰 ``ctx.storage`` 的模块（当前为空；有例外就在这里逐条写明理由）
STORAGE_ALLOWED: frozenset[str] = frozenset()

_SRC_ROOT = Path(__file__).resolve().parent.parent / "apexpilot-framework" / "src" / "apexpilot"


def _storage_attr_accesses(path: Path) -> list[int]:
    """返回该文件里出现 ``X.storage`` 属性访问的行号。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr == "storage"
    ]


def test_no_bare_storage_in_shared_bound_code() -> None:
    """#32：``modules/`` 与 ``gateway/`` 不得直接访问 ``ctx.storage``。

    Q-12 的承诺是「shared 拓扑下租户隔离由 app 自管」。如果这两个目录里的代码
    绕过封装直接读写 ``ctx.storage``，那个承诺就没有落点——租户条件会被漏掉，
    而且没人能看出来漏在哪。这条测试把承诺变成可执行的检查。

    强度不高（拦不住「间接拿到」），但比文档里一句没人验的话强。
    """
    offenders: list[str] = []
    for folder in ("modules", "gateway"):
        base = _SRC_ROOT / folder
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            relative = path.relative_to(_SRC_ROOT).as_posix()
            if relative in STORAGE_ALLOWED:
                continue
            for lineno in _storage_attr_accesses(path):
                offenders.append(f"{relative}:{lineno}")

    assert offenders == [], (
        "以下位置直接访问了 .storage，绕过了租户隔离封装："
        + "、".join(offenders)
    )
