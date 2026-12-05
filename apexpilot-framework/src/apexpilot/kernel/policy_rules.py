"""内置策略规则。

:class:`apexpilot.kernel.PolicyEngine` 是引擎——它知道怎么跑规则、怎么 fail-closed、
怎么记账配额。但它一条规则都不自带：装规则是装配方的责任。这个文件的定位就是
「一组够用的通用规则」，让装配的人不必从零写。

**为什么放 kernel 而不是 modules**：这些规则只依赖 ``Principal`` / ``Action`` /
``Decision`` 三个同层类型，零额外依赖。放进 ``modules/`` 的后果是——想用
``PolicyEngine`` 就得装某个业务模块，而权限是所有 app 的共性需求。

**共同约定**：所有规则的 ``evaluate`` 返回 ``Decision``；``allowed=False`` 时
``reason`` 必须说清「为什么拒」，因为这句话会出现在日志和用户提示里，而
「无权限」三个字对排查毫无帮助。
"""

from __future__ import annotations

from typing import Any

from .policy import Action, Decision, Principal

__all__ = (
    "AllowAll",
    "DenyAll",
    "DenyAnonymous",
    "RequireAnyScope",
    "RequireScope",
    "RequireTenant",
    "TenantMatch",
)


class _Rule:
    """规则基类：只提供 ``__repr__`` 与参数校验的小工具。"""

    __slots__ = ("name",)

    name: str

    def __repr__(self) -> str:
        shown = [
            f"{slot}={getattr(self, slot)!r}" for slot in self.__slots__ if slot != "name"
        ]
        return f"{type(self).__name__}({', '.join(shown)})"

    @staticmethod
    def _text(value: Any, what: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{what} 必须是非空字符串，当前为 {value!r}")
        return value.strip()


class RequireScope(_Rule):
    """要求持有指定 scope；匿名主体直接拒绝。

    匿名也拒是刻意的：不给「匿名恰好带着一个 scope」留解释空间。一个未认证的
    请求不该因为请求里带了某个字符串就获得授权。
    """

    __slots__ = ("name", "scope")

    def __init__(self, scope: str, *, name: str = "require_scope") -> None:
        self.scope = self._text(scope, "scope")
        self.name = self._text(name, "name")

    def evaluate(self, principal: Principal, action: Action) -> Decision:
        if principal.is_anonymous:
            return Decision(False, f"匿名主体不得使用 {self.scope}", self.name)
        if principal.has_scope(self.scope):
            return Decision(True, "", self.name)
        return Decision(
            False,
            f"缺少 scope {self.scope!r}（主体 {principal.subject_id} 持有："
            f"{', '.join(sorted(principal.scopes)) or '无'}）",
            self.name,
        )


class RequireAnyScope(_Rule):
    """持有 ``scopes`` 中任意一个即放行。

    空列表在构造期报错：空集合的语义是「谁来都拒」，那应该显式用 :class:`DenyAll`，
    而不是一个看起来配了权限、实际什么都没配的规则。
    """

    __slots__ = ("name", "scopes")

    def __init__(self, *scopes: str, name: str = "require_any_scope") -> None:
        if not scopes:
            raise ValueError(
                "RequireAnyScope 至少要一个 scope：空集合等于「谁来都拒」，请改用 DenyAll()"
            )
        self.scopes = frozenset(self._text(scope, "scope") for scope in scopes)
        self.name = self._text(name, "name")

    def evaluate(self, principal: Principal, action: Action) -> Decision:
        if principal.is_anonymous:
            return Decision(False, "匿名主体不得通过 scope 校验", self.name)
        if principal.scopes & self.scopes:
            return Decision(True, "", self.name)
        return Decision(
            False,
            f"缺少任一所需 scope（需 {' / '.join(sorted(self.scopes))}）",
            self.name,
        )


class DenyAnonymous(_Rule):
    """拒绝未认证主体。

    **不靠 ``subject_id`` 是否为空来判断**：匿名主体完全可能带着一个占位 id，
    那种判断迟早放进去一个不该放的请求。``is_anonymous`` 是认证层的结论，只有
    它可信。
    """

    __slots__ = ("name",)

    def __init__(self, *, name: str = "deny_anonymous") -> None:
        self.name = self._text(name, "name")

    def evaluate(self, principal: Principal, action: Action) -> Decision:
        if principal.is_anonymous:
            return Decision(
                False,
                f"该操作需要已认证身份（{action.verb} {action.resource}）",
                self.name,
            )
        return Decision(True, "", self.name)


class RequireTenant(_Rule):
    """要求主体带租户。

    只在 ``isolation="shared"`` 的 app 里需要；``isolated`` 拓扑下租户恒等于
    app 本身，装配这条只会让所有请求都过不去。
    """

    __slots__ = ("name",)

    def __init__(self, *, name: str = "require_tenant") -> None:
        self.name = self._text(name, "name")

    def evaluate(self, principal: Principal, action: Action) -> Decision:
        if principal.is_anonymous:
            return Decision(False, "匿名主体没有租户", self.name)
        if principal.tenant_id and principal.tenant_id.strip():
            return Decision(True, "", self.name)
        return Decision(
            False,
            f"主体 {principal.subject_id} 未归属任何租户（该 app 是 shared 拓扑）",
            self.name,
        )


class TenantMatch(_Rule):
    """资源归属的租户必须等于主体的租户——Q-12 在运行时的落点。

    调用方在 ``action.context`` 里声明资源的归属租户::

        Action(resource="order", verb="read",
               context={"resource_tenant": order.tenant_id})

    **``context`` 里没有这个字段时拒绝，不是放行**：「调用方忘了填」和「确认它
    属于我」在数据上无法区分，fail-closed 是唯一安全的方向。拒绝理由会点明
    「缺少归属字段」，让忘记填的人一眼看到原因，而不是收到一句含糊的「无权限」。
    """

    __slots__ = ("field", "name")

    def __init__(self, *, field: str = "resource_tenant", name: str = "tenant_match") -> None:
        self.field = self._text(field, "field")
        self.name = self._text(name, "name")

    def evaluate(self, principal: Principal, action: Action) -> Decision:
        if principal.is_anonymous:
            return Decision(False, "匿名主体不参与租户归属判定", self.name)
        if not principal.tenant_id:
            return Decision(
                False,
                f"主体 {principal.subject_id} 没有租户，无法判定资源归属",
                self.name,
            )
        if self.field not in action.context:
            return Decision(
                False,
                f"动作缺少归属字段 {self.field!r}：无法确认 {action.resource} 属于哪个租户",
                self.name,
            )
        resource_tenant = action.context[self.field]
        if resource_tenant != principal.tenant_id:
            return Decision(
                False,
                f"跨租户访问：资源属于 {resource_tenant!r}，"
                f"主体属于 {principal.tenant_id!r}",
                self.name,
            )
        return Decision(True, "", self.name)


class AllowAll(_Rule):
    """永远放行。

    存在的理由很实际：``PolicyEngine`` 无规则时 fail-closed（这是对的，不改），
    但 demo、测试、以及「这个 app 确实不设限」的内网工具需要一条明确的通道。
    **有这个显式类型，「没配规则」和「确认不限」就成了两件不同的事**——前者
    仍然拒绝。
    """

    __slots__ = ("name",)

    def __init__(self, *, name: str = "allow_all") -> None:
        self.name = self._text(name, "name")

    def evaluate(self, principal: Principal, action: Action) -> Decision:
        return Decision(True, "显式放行", self.name)


class DenyAll(_Rule):
    """永远拒绝。用于关停某个入口，或作为「暂未开放」的显式占位。"""

    __slots__ = ("name",)

    def __init__(self, *, name: str = "deny_all") -> None:
        self.name = self._text(name, "name")

    def evaluate(self, principal: Principal, action: Action) -> Decision:
        return Decision(False, f"该操作已关闭（{action.verb} {action.resource}）", self.name)
