"""统一判定入口：鉴权 / 租户 / 配额的**唯一判定点**。

为什么收敛到一个入口：判定散写在业务代码里时，“某条路径忘了判”无法被审计发现。
这里把规则列表与配额计数收进一个对象，业务侧只调 :meth:`PolicyEngine.evaluate`
与 :meth:`PolicyEngine.consume_quota`。

四条刻意的行为约定（偏保守，宁可误拒不可误放）：

1. **无规则默认拒绝**（fail-closed）：没有配置策略就是“没人批准”，不是“默认允许”；
2. **任一规则拒绝即拒绝**：规则之间是“与”关系，不存在“有规则放行就够了”；
3. **规则抛异常视为拒绝**：规则自身的 bug 不能变成一次放行；
4. **规则与配额计数只属该实例**：判定只读自己 app 的配置，两个 app 的配额各算各的。

边界：不做登录、不发 token、不读数据库。租户边界由调用方通过 :class:`Principal` 传入。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Protocol, runtime_checkable

__all__ = ("Principal", "Action", "Decision", "PolicyRule", "PolicyEngine")

#: 没有任何规则命中时给出的事由。措辞保持稳定，便于监控按字符串聚合。
_NO_RULE_REASON = "无匹配策略"


@dataclass(frozen=True)
class Principal:
    """发起方身份：主体、租户、可见范围。

    ``is_anonymous`` 显式标出未认证身份：规则里通常直接拒掉匿名主体，
    比靠 ``subject_id`` 是否为空来判断更不容易出错。
    """

    subject_id: str
    tenant_id: str | None = None
    scopes: frozenset[str] = frozenset()
    is_anonymous: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.subject_id, str) or not self.subject_id.strip():
            raise ValueError(f"subject_id 必须是非空字符串，当前为 {self.subject_id!r}")
        object.__setattr__(self, "subject_id", self.subject_id.strip())
        object.__setattr__(self, "scopes", frozenset(self.scopes))

    def has_scope(self, scope: str) -> bool:
        """是否持有某个 scope（``scopes`` 里的字符串区分大小写）。"""
        return scope in self.scopes


@dataclass(frozen=True)
class Action:
    """被请求的动作：对什么资源、做什么、附带条件。

    ``context`` 放判定需要的补充信息（资源归属、请求来源等），由调用方填充；
    判定引擎不假设它的结构，规则想读什么自己读。
    """

    resource: str
    verb: str
    context: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("resource", "verb"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} 必须是非空字符串，当前为 {value!r}")
        if not isinstance(self.context, Mapping):
            raise TypeError(f"context 必须是 Mapping，当前为 {type(self.context).__name__}")


@dataclass(frozen=True)
class Decision:
    """判定结果。``reason`` 面向运维与用户提示，要写“为什么拒”，不要只写“拒绝”。"""

    allowed: bool
    reason: str = ""
    policy_name: str = ""


@runtime_checkable
class PolicyRule(Protocol):
    """一条策略规则。实现在 modules / 宿主侧，内核只按协议调用。"""

    name: str

    def evaluate(self, principal: Principal, action: Action) -> Decision:
        """返回该规则的判定；``allowed=False`` 即整体拒绝。"""
        ...  # pragma: no cover - 协议声明


class PolicyEngine:
    """规则列表 + 配额账本的持有者，**归属单个 app**。

    规则与配额都在实例上，跨实例不共享；需要共享的宿主显式传同一个实例即可。
    """

    __slots__ = ("_app_id", "_rules", "_quota_limits", "_quota_used", "_lock")

    def __init__(self, app_id: str) -> None:
        self._app_id = app_id
        self._rules: list[PolicyRule] = []
        self._quota_limits: dict[str, int] = {}
        self._quota_used: dict[tuple[str, str], int] = {}
        self._lock = threading.RLock()

    @property
    def app_id(self) -> str:
        """本引擎归属的 app 标识。"""
        return self._app_id

    # -------------------------------------------------------------------- 规则
    def add_rule(self, rule: PolicyRule) -> None:
        """追加一条规则。允许同名：规则名只用于结果说明，不承担唯一性。"""
        if not callable(getattr(rule, "evaluate", None)):
            raise TypeError("rule 必须实现 evaluate(principal, action) -> Decision")
        with self._lock:
            self._rules.append(rule)

    def evaluate(self, principal: Principal, action: Action) -> Decision:
        """依次执行全部规则：任一拒绝即拒绝；规则异常同样视为拒绝。"""
        with self._lock:
            rules = tuple(self._rules)
        if not rules:
            return Decision(allowed=False, reason=_NO_RULE_REASON)

        passed: list[str] = []
        for rule in rules:
            name = _rule_name(rule)
            try:
                decision = rule.evaluate(principal, action)
            except Exception as exc:  # noqa: BLE001 - 规则 bug 不能变成放行
                return Decision(
                    allowed=False,
                    reason=f"策略规则 {name} 执行失败：{type(exc).__name__}: {exc}",
                    policy_name=name,
                )
            if not isinstance(decision, Decision):
                return Decision(
                    allowed=False,
                    reason=f"策略规则 {name} 未返回 Decision（实际 {type(decision).__name__}）",
                    policy_name=name,
                )
            if not decision.allowed:
                return Decision(
                    allowed=False,
                    reason=decision.reason or f"策略规则 {name} 拒绝",
                    policy_name=decision.policy_name or name,
                )
            passed.append(name)
        return Decision(allowed=True, reason="全部策略通过", policy_name="、".join(passed))

    # -------------------------------------------------------------------- 配额
    def register_quota(self, resource: str, limit: int) -> None:
        """为某资源登记总量上限（覆盖旧值）。``limit`` 必须非负。"""
        if not isinstance(resource, str) or not resource.strip():
            raise ValueError(f"resource 必须是非空字符串，当前为 {resource!r}")
        if not isinstance(limit, int) or isinstance(limit, bool):
            raise TypeError(f"limit 必须是整数，当前为 {type(limit).__name__}")
        if limit < 0:
            raise ValueError(f"limit 不能为负，当前为 {limit!r}")
        with self._lock:
            self._quota_limits[resource.strip()] = limit

    def consume_quota(self, tenant_id: str, resource: str, amount: int = 1) -> Decision:
        """按租户占用配额：超限返回拒绝并给出已用 / 上限，未登记配额则表示不限制。

        未登记配额的资源按“没有上限”处理：配额是可选治理项，忘登记不该让业务全线失败。
        """
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError(f"tenant_id 必须是非空字符串，当前为 {tenant_id!r}")
        if not isinstance(resource, str) or not resource.strip():
            raise ValueError(f"resource 必须是非空字符串，当前为 {resource!r}")
        if not isinstance(amount, int) or isinstance(amount, bool):
            raise TypeError(f"amount 必须是整数，当前为 {type(amount).__name__}")
        if amount <= 0:
            raise ValueError(f"amount 必须为正整数，当前为 {amount!r}")

        key = (tenant_id.strip(), resource.strip())
        with self._lock:
            limit: Optional[int] = self._quota_limits.get(key[1])
            if limit is None:
                return Decision(
                    allowed=True,
                    reason=f"资源 {key[1]} 未登记配额，按不限制处理",
                    policy_name=f"quota:{key[1]}",
                )
            used = self._quota_used.get(key, 0)
            if used + amount > limit:
                return Decision(
                    allowed=False,
                    reason=f"配额超限：已用 {used}，本次申请 {amount}，上限 {limit}",
                    policy_name=f"quota:{key[1]}",
                )
            self._quota_used[key] = used + amount
            return Decision(
                allowed=True,
                reason=f"配额已占用 {used + amount}/{limit}",
                policy_name=f"quota:{key[1]}",
            )

    def used_quota(self, tenant_id: str, resource: str) -> int:
        """查询某租户在某资源上已占用的数量（诊断 / 对账用）。"""
        with self._lock:
            return self._quota_used.get((tenant_id, resource), 0)

    def __repr__(self) -> str:
        return (
            f"PolicyEngine(app_id={self._app_id!r}, rules={len(self._rules)}, "
            f"quotas={sorted(self._quota_limits)})"
        )


def _rule_name(rule: Any) -> str:
    """取规则名：优先 ``name`` 属性，退化为类名，便于拒绝信息可读。"""
    name = getattr(rule, "name", None)
    if isinstance(name, str) and name:
        return name
    return type(rule).__name__
