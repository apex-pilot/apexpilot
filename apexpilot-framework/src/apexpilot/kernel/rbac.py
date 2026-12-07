"""RBAC / ABAC 细粒度权限（Q-17）。

分工先说清楚，否则会和 ``gateway/auth`` 打架：

```
gateway/auth  粗粒度准入  token 有效吗？有 scope 吗？          ——「你能不能进这扇门」
kernel/rbac   细粒度资源  这个租户的角色能碰哪条记录？            ——「进门后能动哪张桌子」
```

两者**不互相替代**：scope 是「一类操作」，capability 是「资源:动作」。一个只有
``chat`` scope 的主体，仍然要在自己租户里被分到 ``knowledge:read`` 才能读知识库。

判定顺序不可调换：

1. 匿名主体直接拒（角色归属需要主体，匿名主体永远没有角色）；
2. 角色 → capability：主体在**本租户**下的角色展开继承链，聚合成 capability 集合；
3. capability 不匹配 → ``insufficient_capability``。理由里**不提资源是否存在**，
   否则 403 就成了一个探测接口；
4. ABAC 策略与角色是**与**关系：任一 deny 命中即拒；有 allow 策略而无一命中则拒；
5. 策略源/角色源不可用 → 一律拒，且理由码是 ``policy_unavailable``——
   与「没权限」分开，否则一次存储故障会被误判成用户权限不足，排查方向全错。

不做的（裁决 §Q-17 写明）：通用策略 DSL、跨租户角色共享、管理 UI/API。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Optional, Protocol, Sequence, Tuple, runtime_checkable

from .errors import ApexPilotError
from .policy import Action, Decision, Principal

__all__ = (
    "Effect",
    "InsufficientCapabilityError",
    "MemoryPolicyStore",
    "MemoryRoleStore",
    "Policy",
    "PolicyStore",
    "PolicyUnavailableError",
    "RbacDecision",
    "RbacEngine",
    "Role",
    "RoleStore",
    "assert_no_cycles",
    "capability_of",
    "capability_matches",
)

# ---------------------------------------------------------------- 理由码
#: 判定通过。
REASON_OK = "ok"
#: 角色没有这个 capability。
REASON_INSUFFICIENT_CAPABILITY = "insufficient_capability"
#: 策略明确拒绝（或白名单未命中）。
REASON_POLICY_DENIED = "policy_denied"
#: 角色源 / 策略源不可用（fail-closed，与「没权限」区分）。
REASON_POLICY_UNAVAILABLE = "policy_unavailable"


def capability_of(action: Action) -> str:
    """``Action`` → capability 字符串 ``resource:verb``。"""
    return f"{action.resource}:{action.verb}"


def capability_matches(pattern: str, capability: str) -> bool:
    """capability 通配匹配。

    支持三种写法，都只匹配**整段**：

    - ``knowledge:read``   精确
    - ``knowledge:*``      该资源的全部动作
    - ``*``                全部（谨慎用，通常只给超级角色）

    不做前缀通配（``know*``）：一旦允许，``knowledge`` 与 ``knowledge_private``
    会一起被放行，而写配置的人看不出这个差别。
    """
    if pattern == capability or pattern == "*":
        return True
    p_res, _, p_verb = pattern.partition(":")
    c_res, _, c_verb = capability.partition(":")
    if not p_verb or not c_verb:
        return False
    return (p_res in ("*", c_res)) and (p_verb in ("*", c_verb))


# ---------------------------------------------------------------- 错误
class InsufficientCapabilityError(ApexPilotError, PermissionError):
    """缺少 capability。

    同时继承 ``PermissionError``：宿主用 ``except PermissionError`` 也能拦住，
    而 ``str(exc)`` 里带的是稳定错误码，不是"拒绝"两个字。
    """

    code = REASON_INSUFFICIENT_CAPABILITY

    def __init__(self, capability: str, *, subject: str = "", roles: Sequence[str] = ()) -> None:
        self.capability = capability
        self.subject = subject
        self.roles = tuple(roles)
        held = f"（当前角色：{', '.join(self.roles)}）" if self.roles else "（没有任何角色）"
        super().__init__(f"{self.code}: 主体 {subject!r} 缺少 capability {capability!r}{held}")


class PolicyUnavailableError(ApexPilotError, RuntimeError):
    """角色源 / 策略源不可用。

    **不要**捕获它去放行——那是把一次存储故障变成一次权限泄漏。
    """

    code = REASON_POLICY_UNAVAILABLE

    def __init__(self, message: str) -> None:
        super().__init__(f"{self.code}: {message}")


# ---------------------------------------------------------------- 模型
class Effect(str, Enum):
    """三态判定。``str`` 枚举是为了直接进 JSON / 日志，不需要翻译层。"""

    ALLOW = "allow"
    DENY = "deny"
    #: 本层不表态。出现场景：策略源里没有任何涉及该 capability 的策略。
    ABSTAIN = "abstain"


@dataclass(frozen=True)
class Role:
    """角色 = 名字 + capability 集合 + 可选的单链继承。

    ``tenant_id`` 为 ``None`` 表示全局角色（所有租户可用）；否则只能在同租户里分配。
    """

    name: str
    capabilities: frozenset[str] = frozenset()
    inherits: Optional[str] = None
    tenant_id: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError(f"Role.name 必须是非空字符串，当前为 {self.name!r}")
        object.__setattr__(self, "name", self.name.strip())
        object.__setattr__(self, "capabilities", frozenset(self.capabilities))
        for capability in self.capabilities:
            if not isinstance(capability, str) or ":" not in capability:
                # 写错的 capability 会让授权静默失效——那是最难查的一类配置错误
                raise ValueError(
                    f"角色 {self.name!r} 的 capability {capability!r} 必须是 'resource:action' 形式"
                )
        if self.inherits is not None and not str(self.inherits).strip():
            raise ValueError("Role.inherits 要么是 None，要么是非空角色名")

    def grants(self, capability: str) -> bool:
        return any(capability_matches(item, capability) for item in self.capabilities)


@dataclass(frozen=True)
class Policy:
    """ABAC 策略：在角色之上再加条件。

    ``effect="allow"`` 是**白名单**语义：一旦某条 allow 策略涉及该 capability，
    必须至少有一条命中，否则拒绝。否则"只写了几条 allow"会变成"其它一概放行"，
    与写的人的本意相反。

    条件字段刻意只有五个，不做通用 DSL——DSL 一旦能算表达式，就得有人维护解释器，
    而真实需求里 90% 的条件是"自己的资源"或"某个租户"。
    """

    name: str
    effect: str = "allow"
    capability: str = "*"
    tenants: Tuple[str, ...] = ()
    require_scopes: frozenset[str] = frozenset()
    #: 要求 ``action.context["owner"]`` 等于发起方主体（"只能动自己的东西"）。
    owner_only: bool = False
    #: 要求 ``action.context`` 里这些键值相等（环境条件，如 ``{"env": "prod"}``）。
    context_equals: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("Policy.name 必须是非空字符串：判定结果要靠它说明原因")
        object.__setattr__(self, "name", self.name.strip())
        if self.effect not in ("allow", "deny"):
            raise ValueError(f"Policy.effect 只支持 allow/deny，当前 {self.effect!r}")
        if ":" not in self.capability and self.capability != "*":
            raise ValueError(
                f"策略 {self.name!r} 的 capability {self.capability!r} 必须是 "
                "'resource:action' 或 '*'"
            )
        object.__setattr__(self, "tenants", tuple(self.tenants))
        object.__setattr__(self, "require_scopes", frozenset(self.require_scopes))
        object.__setattr__(self, "context_equals", dict(self.context_equals))

    def applies(self, tenant_id: Optional[str], capability: str) -> bool:
        """这条策略是否**涉及**该请求（不看条件是否满足，只看范围）。"""
        if self.tenants and (tenant_id or "") not in self.tenants:
            return False
        return capability_matches(self.capability, capability)

    def matches(
        self, principal: Principal, action: Action, capability: str
    ) -> bool:
        """这条策略的条件是否全部满足（与 ``applies`` 合起来才是"命中"）。"""
        if not self.applies(principal.tenant_id, capability):
            return False
        if self.require_scopes and not self.require_scopes <= principal.scopes:
            return False
        if self.owner_only:
            owner = action.context.get("owner")
            if owner != principal.subject_id:
                return False
        for key, expected in self.context_equals.items():
            if action.context.get(key) != expected:
                return False
        return True


@dataclass(frozen=True)
class RbacDecision:
    """判定结果。

    ``effect`` 是**最终**结论；``policy_effect`` 单独记策略层说了什么——出问题时
    第一个要回答的问题是"角色没过还是策略没过"，混成一个布尔值就答不了。
    """

    effect: Effect
    reason_code: str = REASON_OK
    reason: str = ""
    roles: Tuple[str, ...] = ()
    matched: Tuple[str, ...] = ()
    policy_effect: Effect = Effect.ABSTAIN

    @property
    def allowed(self) -> bool:
        return self.effect is Effect.ALLOW

    def raise_for_denied(self) -> "RbacDecision":
        """拒绝就抛异常（HTTP 层据此出 403），通过则原样返回。"""
        if self.effect is Effect.ALLOW:
            return self
        if self.reason_code == REASON_POLICY_UNAVAILABLE:
            raise PolicyUnavailableError(self.reason)
        raise InsufficientCapabilityError(self.reason, subject="")

    def __bool__(self) -> bool:
        return self.allowed


def assert_no_cycles(roles: Sequence[Role]) -> None:
    """批量自检角色继承链，成环就抛 ``ValueError``。

    为什么需要它：``MemoryRoleStore.add_role`` 要求"父角色先注册"，逐个装配时天然
    不会成环；但宿主从库/配置里**一次读出一批**角色时，库里可能已经存在
    ``a → b → a``——那种数据在库里合法，展开时才死循环。
    """
    table = {role.name: role for role in roles}
    for role in roles:
        seen = {role.name}
        path = [role.name]
        current = role.inherits
        while current is not None:
            path.append(current)
            if current in seen:
                raise ValueError(f"角色继承成环：{' → '.join(path)}")
            seen.add(current)
            parent = table.get(current)
            if parent is None:
                break
            current = parent.inherits


# ---------------------------------------------------------------- 存储协议
@runtime_checkable
class RoleStore(Protocol):
    """角色与分配。数据由宿主提供，SDK 只带内存实现（测试 / 嵌入形态用）。"""

    def role(self, name: str) -> Optional[Role]: ...

    def roles_of(self, subject_id: str, tenant_id: str) -> Sequence[str]:
        """该主体在**该租户**下的角色名。跨租户不共享。"""
        ...


@runtime_checkable
class PolicyStore(Protocol):
    """ABAC 策略集合，按租户取。"""

    def policies_for(self, tenant_id: str) -> Sequence[Policy]: ...


# ---------------------------------------------------------------- 内存实现
class MemoryRoleStore:
    """进程内角色表。

    三条装配期校验，都对应一种"上线后才发现"的事故：

    - 继承目标必须**已存在**（先加父角色）：否则继承链断在半路，capability 静默丢失；
    - 不允许成环：``a → b → a`` 会让展开变成死循环；
    - 分配时必须能解析到角色：拼错角色名等于没授权，但不会有任何报错。
    """

    __slots__ = ("_roles", "_assignments")

    def __init__(self) -> None:
        self._roles: dict[str, Role] = {}
        #: (tenant_id, subject_id) → 角色名有序集合（去重但保持顺序）
        self._assignments: dict[tuple[str, str], dict[str, None]] = {}

    # ------------------------------------------------------------------ 装配
    def add_role(self, role: Role) -> None:
        if not isinstance(role, Role):
            raise TypeError(f"add_role 只接受 Role，当前 {type(role).__name__}")
        if role.name in self._roles:
            raise ValueError(f"角色重名：{role.name!r}（静默覆盖会让「谁最终生效」不可推断）")
        if role.inherits is not None:
            parent = self._roles.get(role.inherits)
            if parent is None:
                raise ValueError(
                    f"角色 {role.name!r} 继承的 {role.inherits!r} 还没注册："
                    "请先加父角色，否则继承链会静默断掉"
                )
            if parent.tenant_id is not None and parent.tenant_id != role.tenant_id:
                raise ValueError(
                    f"角色 {role.name!r}（租户 {role.tenant_id!r}）不能继承"
                    f"租户 {parent.tenant_id!r} 的角色 {parent.name!r}：不做跨租户角色共享"
                )
            self._assert_no_cycle(role)
        self._roles[role.name] = role

    def _assert_no_cycle(self, role: Role) -> None:
        seen = {role.name}
        current = role.inherits
        while current is not None:
            if current in seen:
                chain = " → ".join([*seen, current])
                raise ValueError(f"角色继承成环：{chain}")
            seen.add(current)
            parent = self._roles.get(current)
            if parent is None:  # pragma: no cover - add_role 已保证存在
                break
            current = parent.inherits

    def assign(self, subject_id: str, tenant_id: str, *role_names: str) -> None:
        if not subject_id or not subject_id.strip():
            raise ValueError("subject_id 不能为空")
        if not tenant_id or not tenant_id.strip():
            raise ValueError("tenant_id 不能为空：角色按租户隔离，空租户等于所有人共享")
        for name in role_names:
            role = self._roles.get(name)
            if role is None:
                raise ValueError(f"未知角色 {name!r}：可用 {sorted(self._roles)}")
            if role.tenant_id is not None and role.tenant_id != tenant_id:
                raise ValueError(
                    f"角色 {name!r} 属于租户 {role.tenant_id!r}，不能分配给租户 {tenant_id!r}"
                )
        bucket = self._assignments.setdefault((tenant_id.strip(), subject_id.strip()), {})
        for name in role_names:
            bucket[name] = None

    def revoke(self, subject_id: str, tenant_id: str, *role_names: str) -> None:
        bucket = self._assignments.get((tenant_id.strip(), subject_id.strip()))
        if bucket is None:
            return
        for name in role_names:
            bucket.pop(name, None)

    # ------------------------------------------------------------------ 查询
    def role(self, name: str) -> Optional[Role]:
        return self._roles.get(name)

    def roles_of(self, subject_id: str, tenant_id: str) -> Tuple[str, ...]:
        bucket = self._assignments.get((tenant_id.strip(), subject_id.strip()))
        return tuple(bucket) if bucket else ()

    def roles(self) -> Tuple[Role, ...]:
        """全部角色（面板 / ``apex doctor`` 用）。"""
        return tuple(self._roles.values())

    def assignments(self) -> Tuple[Tuple[str, str, Tuple[str, ...]], ...]:
        """全部分配，形如 ``(tenant, subject, roles)``（面板用）。"""
        return tuple(
            (tenant, subject, tuple(names))
            for (tenant, subject), names in self._assignments.items()
        )

    def capabilities_of(self, subject_id: str, tenant_id: str) -> frozenset[str]:
        """展开继承链后的 capability 并集（排障用：面板上能直接看到"实际拿到了什么"）。"""
        collected: set[str] = set()
        for name in self.roles_of(subject_id, tenant_id):
            current = self._roles.get(name)
            seen: set[str] = set()
            while current is not None and current.name not in seen:
                seen.add(current.name)
                collected |= set(current.capabilities)
                current = self._roles.get(current.inherits) if current.inherits else None
        return frozenset(collected)


class MemoryPolicyStore:
    """进程内策略表。按租户过滤：``Policy.tenants`` 为空的策略对所有租户生效。"""

    __slots__ = ("_policies",)

    def __init__(self) -> None:
        self._policies: list[Policy] = []

    def add(self, policy: Policy) -> None:
        if not isinstance(policy, Policy):
            raise TypeError(f"add 只接受 Policy，当前 {type(policy).__name__}")
        if any(item.name == policy.name for item in self._policies):
            raise ValueError(f"策略重名：{policy.name!r}")
        self._policies.append(policy)

    def policies_for(self, tenant_id: str) -> Tuple[Policy, ...]:
        return tuple(
            item for item in self._policies if not item.tenants or tenant_id in item.tenants
        )

    def __len__(self) -> int:
        return len(self._policies)


# ---------------------------------------------------------------- 判定引擎
class RbacEngine:
    """判定入口。``policy_store`` 可省——只做 RBAC 时就别引入 ABAC 的复杂度。"""

    __slots__ = ("_policy_store", "_role_store")

    def __init__(
        self,
        role_store: RoleStore,
        policy_store: Optional[PolicyStore] = None,
    ) -> None:
        if not isinstance(role_store, RoleStore):
            raise TypeError("role_store 必须实现 role() / roles_of()")
        self._role_store = role_store
        self._policy_store = policy_store

    # ------------------------------------------------------------------ 判定
    def check(self, principal: Principal, action: Action) -> RbacDecision:
        """三态判定，**从不抛异常**（异常从 ``require`` 走）。"""
        capability = capability_of(action)
        tenant = principal.tenant_id or ""

        if principal.is_anonymous:
            # 匿名主体没有租户归属，任何细粒度授权都无从谈起
            return RbacDecision(
                effect=Effect.DENY,
                reason_code=REASON_INSUFFICIENT_CAPABILITY,
                reason="匿名主体没有任何角色",
            )

        try:
            role_names = tuple(self._role_store.roles_of(principal.subject_id, tenant))
            capabilities = self._capabilities_of(role_names)
        except Exception as exc:  # noqa: BLE001 - 存储故障必须 fail-closed
            return RbacDecision(
                effect=Effect.DENY,
                reason_code=REASON_POLICY_UNAVAILABLE,
                reason=f"角色源不可用：{type(exc).__name__}: {exc}",
            )

        if not any(capability_matches(item, capability) for item in capabilities):
            # 理由里只出现 capability，不出现资源 id——403 不该变成存在性探测接口
            return RbacDecision(
                effect=Effect.DENY,
                reason_code=REASON_INSUFFICIENT_CAPABILITY,
                reason=capability,
                roles=role_names,
            )

        return self._apply_policies(principal, action, capability, role_names)

    def _capabilities_of(self, role_names: Sequence[str]) -> frozenset[str]:
        collected: set[str] = set()
        for name in role_names:
            current = self._role_store.role(name)
            seen: set[str] = set()
            while current is not None and current.name not in seen:
                seen.add(current.name)
                collected |= set(current.capabilities)
                current = (
                    self._role_store.role(current.inherits) if current.inherits else None
                )
        return frozenset(collected)

    def _apply_policies(
        self,
        principal: Principal,
        action: Action,
        capability: str,
        role_names: Tuple[str, ...],
    ) -> RbacDecision:
        if self._policy_store is None:
            return RbacDecision(
                effect=Effect.ALLOW,
                reason_code=REASON_OK,
                reason="角色授予",
                roles=role_names,
                policy_effect=Effect.ABSTAIN,
            )

        try:
            policies = tuple(self._policy_store.policies_for(principal.tenant_id or ""))
        except Exception as exc:  # noqa: BLE001 - 同上，fail-closed
            return RbacDecision(
                effect=Effect.DENY,
                reason_code=REASON_POLICY_UNAVAILABLE,
                reason=f"策略源不可用：{type(exc).__name__}: {exc}",
                roles=role_names,
            )

        involving = [item for item in policies if item.applies(principal.tenant_id, capability)]
        if not involving:
            # 策略层不表态：角色说了算
            return RbacDecision(
                effect=Effect.ALLOW,
                reason_code=REASON_OK,
                reason="角色授予（无相关策略）",
                roles=role_names,
                policy_effect=Effect.ABSTAIN,
            )

        denied = [
            item
            for item in involving
            if item.effect == "deny" and item.matches(principal, action, capability)
        ]
        if denied:
            return RbacDecision(
                effect=Effect.DENY,
                reason_code=REASON_POLICY_DENIED,
                reason=f"策略 {denied[0].name!r} 拒绝",
                roles=role_names,
                matched=tuple(item.name for item in denied),
                policy_effect=Effect.DENY,
            )

        allows = [item for item in involving if item.effect == "allow"]
        if allows:
            hits = [item for item in allows if item.matches(principal, action, capability)]
            if not hits:
                # 白名单语义：写了 allow 策略就表示「只能在这些条件下」，其它一概拒
                return RbacDecision(
                    effect=Effect.DENY,
                    reason_code=REASON_POLICY_DENIED,
                    reason="未命中任何允许策略",
                    roles=role_names,
                    matched=tuple(item.name for item in allows),
                    policy_effect=Effect.DENY,
                )
            return RbacDecision(
                effect=Effect.ALLOW,
                reason_code=REASON_OK,
                reason=f"策略 {hits[0].name!r} 允许",
                roles=role_names,
                matched=tuple(item.name for item in hits),
                policy_effect=Effect.ALLOW,
            )

        return RbacDecision(
            effect=Effect.ALLOW,
            reason_code=REASON_OK,
            reason="角色授予（deny 策略未命中）",
            roles=role_names,
            policy_effect=Effect.ABSTAIN,
        )

    def require(self, principal: Principal, action: Action) -> RbacDecision:
        """判定并抛异常（HTTP 层据此出 403 / 503）。"""
        decision = self.check(principal, action)
        if decision.effect is Effect.DENY:
            if decision.reason_code == REASON_POLICY_UNAVAILABLE:
                raise PolicyUnavailableError(decision.reason)
            raise InsufficientCapabilityError(
                decision.reason, subject=principal.subject_id, roles=decision.roles
            )
        return decision

    # ------------------------------------------------------------------ 组合
    def as_rule(self, name: str = "rbac") -> Any:
        """包成 ``PolicyRule``，可直接 ``PolicyEngine.add_rule(...)``。

        注意两者的判定强度不同：``PolicyEngine`` 是「全部规则都通过才放行」，
        把 RBAC 挂进去就等于「既要有 scope 又要有 capability」——这正是想要的效果，
        但如果宿主只想用 RBAC，就不要同时挂 ``DenyAll`` 之类。
        """
        engine = self

        class _RbacRule:
            def __init__(self) -> None:
                self.name = name

            def evaluate(self, principal: Principal, action: Action) -> Decision:
                decision = engine.check(principal, action)
                if decision.allowed:
                    return Decision(allowed=True, reason=decision.reason, policy_name=name)
                return Decision(
                    allowed=False,
                    reason=f"{decision.reason_code}: {decision.reason}",
                    policy_name=f"{name}:{decision.reason_code}",
                )

        return _RbacRule()

    def __repr__(self) -> str:
        return (
            "RbacEngine(policies="
            f"{'on' if self._policy_store is not None else 'off'})"
        )
