"""限流服务：规则选择 + 键计算 + 判定，三件事都收在一个入口里。

为什么必须有这个「face」而不是让中间件直接拿桶：

- **键的计算方式要和认证口径一致**。认证那边认定 ``sub`` 是身份，限流这边就必须
  用同一个键；两处各写一遍，迟早出现「认证按 sub、限流按 token」的历史缺陷；
- **规则选择要有唯一实现**。中间件、模型网关、工具桥各写一遍「按路由找规则」，
  三份实现会给出三种答案（最长前缀 vs 首个匹配 vs 全量匹配）；
- **拒绝要抛同一种异常**。HTTP 门面据此映射 429，模型网关据此重试，
  换成自定义异常就得两处都改。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

from ...kernel.policy import Principal
from .models import RateDecision, RateLimit, RateRule, RateStats
from .stores import BucketStore, MemoryBucketStore

__all__ = ("RateLimitService", "RateLimiter")


class _RuleBook:
    """规则选择 + 键计算：同步与异步服务共用的唯一实现。

    这两件事与 IO 无关，却最容易被两处写歪：规则要按**最长前缀**选（不是首个匹配、
    也不是全量匹配），键**永远优先取身份 ``sub``**（用凭证做键等于刷新一次 token
    就重置额度）。分成两份实现的话，异步版迟早和同步版给出不同答案。
    """

    __slots__ = ("_default", "_rules")

    def __init__(
        self, *, default: RateLimit | None = None, rules: Sequence[RateRule] = ()
    ) -> None:
        self._default = default
        self._rules = tuple(sorted(rules, key=lambda rule: rule.specificity, reverse=True))

    # ------------------------------------------------------------------ 规则
    @property
    def rules(self) -> tuple[RateRule, ...]:
        return self._rules

    def rule_for(self, route: str, method: str = "") -> RateRule | None:
        """按最长前缀选规则。没有匹配且没有兜底时返回 ``None``（= 不限流）。"""
        for rule in self._rules:
            if rule.matches(route, method):
                return rule
        if self._default is None:
            return None
        # 兜底也包成规则，好让决策里始终能报出「用的是哪条规则」
        return self._fallback_rule()

    def _fallback_rule(self) -> RateRule:
        return RateRule(name="default", limit=self._default)  # type: ignore[arg-type]

    def _rule_names(self) -> tuple[str, ...]:
        names = tuple(rule.name for rule in self._rules)
        return names + ("default",) if self._default is not None else names

    # ------------------------------------------------------------------ 键
    def key_for(
        self,
        principal: Principal | None = None,
        *,
        ip: str = "",
        tenant: str | None = None,
        rule: RateRule | None = None,
        route: str = "",
    ) -> str:
        """算出桶的键。

        ``tenant`` 规则在缺租户时**退化为身份键**，而不是把所有匿名租户塞进同一个桶：
        合成一个桶会让「一个租户刷爆」演变成「所有人一起被限」，而真正的
        「必须带租户」由 ``gateway.tenant`` 的 require 语义拒绝，两件事不混在这里做。
        """
        mode = rule.key if rule is not None else "principal"

        if mode == "route":
            return f"route:{route or '/'}"
        if mode == "ip":
            return f"ip:{ip or 'unknown'}"
        if mode == "tenant":
            resolved = tenant or (principal.tenant_id if principal is not None else None)
            if resolved:
                return f"tenant:{resolved}"
            # 退化：明确标出来，免得管理端以为「租户维度已经生效」
            mode = "principal"

        if principal is not None and not principal.is_anonymous:
            return f"sub:{principal.subject_id}"
        return f"ip:{ip or 'unknown'}"


class RateLimitService(_RuleBook):
    """限流判定入口（同步）。

    :param store: 计数存储，默认单机内存；多实例部署要换成共享存储实现。
    :param clock: 时钟，测试注入用。单机用 ``time.monotonic``——系统时钟回拨时单调
        时钟不会让桶凭空复活。**多实例共用存储时必须换 ``time.time``**：各机器的
        monotonic 起点不同，混用会让同一把桶在不同副本上算出不同剩余额度。
    """

    __slots__ = ("_allowed", "_clock", "_denied", "_lock", "_store")

    def __init__(
        self,
        *,
        default: RateLimit | None = None,
        rules: Sequence[RateRule] = (),
        store: BucketStore | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        super().__init__(default=default, rules=rules)
        self._store: BucketStore = store if store is not None else MemoryBucketStore()
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._allowed = 0
        self._denied = 0
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ 判定
    def check(
        self,
        principal: Principal | None = None,
        *,
        ip: str = "",
        tenant: str | None = None,
        route: str = "",
        method: str = "",
        cost: float | None = None,
    ) -> RateDecision:
        """判一次并扣令牌。超限抛 ``RateLimitedError``（与老接口一致）。

        需要「不抛异常、只看结果」时用 :meth:`would_allow`。
        """
        decision = self.would_allow(
            principal, ip=ip, tenant=tenant, route=route, method=method, cost=cost
        )
        if not decision.allowed:
            raise _rate_limited(decision.key, decision.retry_after)
        return decision

    def would_allow(
        self,
        principal: Principal | None = None,
        *,
        ip: str = "",
        tenant: str | None = None,
        route: str = "",
        method: str = "",
        cost: float | None = None,
    ) -> RateDecision:
        """同上但**不抛异常**。给「被限流也要回结构化结果」的场景用。"""
        rule = self.rule_for(route, method)
        if rule is None:
            # 没配规则 = 不限流。返回一个合法的「放行」决策，而不是 None：
            # 调用方不该为了「没配置」多写一个分支。
            return RateDecision(allowed=True, key="", rule="none", remaining=float("inf"))
        key = self.key_for(principal, ip=ip, tenant=tenant, rule=rule, route=route)
        return self.consume(key, rule=rule, cost=cost)

    def consume(
        self, key: str, *, rule: RateRule | None = None, cost: float | None = None
    ) -> RateDecision:
        """按已算好的键扣令牌。老 ``RateLimiter`` 走的就是这条路径。"""
        effective = rule if rule is not None else self._fallback_rule()
        amount = effective.cost if cost is None else cost
        if amount <= 0:
            raise ValueError(f"cost 必须为正数，当前为 {amount!r}")

        allowed, remaining, retry_after = self._store.take(
            key, effective.limit, cost=amount, now=self._clock()
        )
        with self._lock:
            if allowed:
                self._allowed += 1
            else:
                self._denied += 1

        return RateDecision(
            allowed=allowed,
            key=key,
            rule=effective.name,
            remaining=remaining,
            retry_after=retry_after,
            capacity=effective.limit.capacity,
        )

    def remaining(self, key: str, *, rule: RateRule | None = None) -> float:
        effective = rule if rule is not None else self._fallback_rule()
        return self._store.peek(key, effective.limit, now=self._clock())

    # ------------------------------------------------------------------ 管理
    def stats(self) -> RateStats:
        """计数快照 + 当前桶数。管理端「限流状态」面板直接读它。"""
        with self._lock:
            allowed, denied = self._allowed, self._denied
        keys = self._store.keys() if hasattr(self._store, "keys") else ()
        return RateStats(
            allowed=allowed, denied=denied, buckets=len(keys), rules=self._rule_names()
        )

    def reset(self, key: str | None = None) -> None:
        """解除限流。``key=None`` 清全部——这是运维的应急阀，也是测试的必备。"""
        self._store.reset(key)
        with self._lock:
            self._allowed = 0
            self._denied = 0

    def keys(self) -> tuple[str, ...]:
        return self._store.keys() if hasattr(self._store, "keys") else ()

    def __repr__(self) -> str:
        return (
            f"RateLimitService(rules={len(self._rules)}, "
            f"default={'none' if self._default is None else self._default.capacity})"
        )


class RateLimiter:
    """单额度限流器：``RateLimitService`` 的薄壳，保留老调用方式。

    存在的唯一理由是兼容：``AuthGateway(rate_limit=...)`` 与一批既有测试都按
    ``RateLimiter(limit).allow(key)`` 用它。**新代码用 :class:`RateLimitService`**，
    它才有分路由与可替换存储。
    """

    __slots__ = ("_service",)

    def __init__(
        self, limit: RateLimit, *, clock: Callable[[], float] | None = None
    ) -> None:
        self._service = RateLimitService(default=limit, clock=clock)

    @property
    def service(self) -> RateLimitService:
        """底层服务。给需要读 ``stats()`` 的调用方用。"""
        return self._service

    def allow(self, key: str) -> None:
        """有额度则扣一个，否则抛 ``RateLimitedError``。"""
        decision = self._service.consume(key)
        if not decision.allowed:
            raise _rate_limited(decision.key, decision.retry_after)

    def remaining(self, key: str) -> float:
        """当前剩余额度（不扣减）。用于观测与响应头。"""
        return self._service.remaining(key)

    def reset(self, key: str | None = None) -> None:
        self._service.reset(key)

    def __repr__(self) -> str:
        return f"RateLimiter({self._service!r})"


def _rate_limited(key: str, retry_after: float) -> Any:
    """构造 ``RateLimitedError``。

    延迟导入是刻意的：``gateway.auth`` 在 ``__init__`` 里 import 本包的 ``RateLimiter``，
    这里若在模块级反向 import 认证包，就会在「先 import auth」的路径上撞到半初始化的包。
    异常本身仍定义在 auth（它是 ``AuthError`` 的子类，HTTP 层据此把它当业务分支
    而不是内部错误打堆栈），只是取用推迟到真正要抛的那一刻。
    """
    from ..auth.errors import RateLimitedError

    return RateLimitedError(key, retry_after)
