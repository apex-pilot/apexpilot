"""模型网关：谁能用哪个模型、能用多少。

三层关系：

```
调用方 ──→ gateway/model ──→ agentkit/model ──→ 供应商
           身份/路由/配额/记账     ModelProvider
```

本模块**不写**供应商适配——那是 ``ModelProvider`` 的事。它只做准入：
解析路由、校验 scope、检查配额、结算记账。

准入顺序不可调换（见 ``_precheck`` 注释），否则配额会变成攻击面。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Dict, Iterable, Optional, Sequence, Tuple

from ...agentkit.message import Message
from ...agentkit.model import ModelChunk, ModelProvider, ModelResponse, Usage
from ...kernel.metering import Meter
from ...kernel.policy import Principal
from .errors import ModelRouteNotFoundError, ModelScopeForbiddenError, QuotaExceededError
from .provider import GatewayProvider
from .quota import MemoryQuotaLedger, QuotaGrant, QuotaLedger, QuotaPolicy

__all__ = ("ModelGateway", "ModelRoute", "QuotaSnapshot")


@dataclass(frozen=True)
class ModelRoute:
    """一条对外路由。

    ``name`` 与 ``provider.model_id`` 故意分离：调用方不该知道供应商叫什么。
    今天 ``smart`` 背后是某个大模型，明天换成本地模型，调用方代码不用动。
    """

    name: str
    provider: ModelProvider
    requires_scope: Optional[str] = None
    description: str = ""

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("ModelRoute.name 不能为空：调用方按它选模型")
        if self.provider is None or not callable(getattr(self.provider, "astream", None)):
            raise TypeError(f"路由 {self.name!r} 的 provider 必须实现 astream()")


@dataclass(frozen=True)
class QuotaSnapshot:
    """某一档配额的当前状态（面板与 /model/quota 用）。"""

    name: str
    used: int
    limit: int
    window_seconds: Optional[float]

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    @property
    def exhausted(self) -> bool:
        return self.used >= self.limit


class ModelGateway:
    """模型调用准入层。

    ``quota_policy`` 给了但 ``ledger`` 没给时**自动建内存账本**——否则配额策略
    静默失效，那是最糟的默认值：运维配了限额，线上却不生效，而且没有任何报错。
    """

    __slots__ = ("_clock", "_ledger", "_meter", "_quota_policy", "_routes")

    def __init__(
        self,
        routes: Iterable[ModelRoute],
        *,
        quota_policy: Optional[QuotaPolicy] = None,
        ledger: Optional[QuotaLedger] = None,
        meter: Optional[Meter] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        table: Dict[str, ModelRoute] = {}
        for route in routes:
            if route.name in table:
                # 静默覆盖会让"路由指向哪个 provider"取决于装配顺序，
                # 排查时只能靠猜。构造时直接失败。
                raise ValueError(f"路由名重复：{route.name!r}")
            table[route.name] = route
        self._routes = table
        self._quota_policy = quota_policy
        self._ledger: Optional[QuotaLedger]
        if quota_policy is not None and ledger is None:
            self._ledger = MemoryQuotaLedger()
        else:
            self._ledger = ledger
        self._meter = meter
        self._clock = clock or time.time

    # ------------------------------------------------------------------ 查询
    def routes(self) -> Tuple[ModelRoute, ...]:
        return tuple(self._routes.values())

    def route(self, name: str) -> ModelRoute:
        found = self._routes.get(name)
        if found is None:
            raise ModelRouteNotFoundError(name, tuple(self._routes))
        return found

    def quota_state(self, principal: Principal) -> Tuple[QuotaSnapshot, ...]:
        """当前主体的各档配额用量。不受限或没配账本时返回空。"""
        if self._quota_policy is None or self._ledger is None:
            return ()
        grant = self._quota_policy.grant_for(principal)
        now = self._clock()
        return tuple(
            QuotaSnapshot(
                name=limit.name,
                used=self._ledger.used(principal.subject_id, limit, now),
                limit=limit.tokens,
                window_seconds=limit.window_seconds,
            )
            for limit in grant.limits
        )

    # ------------------------------------------------------------------ 视图
    def provider_for(self, principal: Principal, model: str) -> ModelProvider:
        """把「某主体 × 某路由」绑成一个 ``ModelProvider``，交给 ``Agent(model=...)``。

        没有它就只剩两条路：要么让 agent 直接打裸 provider（scope / 配额 / 记账
        全失效），要么每个宿主把同一段绑定代码重写一遍——而「怎么绑」不该是
        各宿主自己的判断。

        **故意不缓存**这个视图：它持有 principal，一旦按 ``(principal, route)``
        缓存，缓存键就成了「谁在用」，而主体数量没有上界。对象本身只有四个字段，
        每请求造一个比管理生命期便宜。
        """
        return GatewayProvider(self, principal, model)

    # ------------------------------------------------------------------ 主入口
    async def ainvoke(
        self,
        principal: Principal,
        model: str,
        messages: Sequence[Message],
        **options: Any,
    ) -> ModelResponse:
        """非流式调用：路由 → 准入 → 执行 → 结算。"""
        route = self.route(model)
        self._precheck(principal, route)
        started = self._clock()
        try:
            response = await route.provider.ainvoke(messages, **options)
        except BaseException:
            # 失败也要留痕：否则"某个路由总在报错"在 meter 上看不出来
            self._settle(principal, route, Usage(), started=started, ok=False)
            raise
        self._settle(principal, route, response.usage, started=started, ok=True)
        return response

    def astream(
        self,
        principal: Principal,
        model: str,
        messages: Sequence[Message],
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        """流式调用。

        刻意做成**普通函数返回异步生成器**而不是 ``async def`` + ``yield``：
        后者的函数体要等第一次 ``anext`` 才执行，于是"路由不存在""没权限"
        "超配额"这些错误会延迟到调用方开始消费时才抛出——调用方在
        ``gateway.astream(...)`` 那行拿不到异常，容易误以为调用已被受理。
        """
        route = self.route(model)
        self._precheck(principal, route)
        return self._astream(route, principal, messages, options)

    # ------------------------------------------------------------------ 内部
    def _precheck(self, principal: Principal, route: ModelRoute) -> None:
        """准入。顺序不可调换。

        1. scope：没有权限的人不该消耗配额——反过来，一个没有 invoke 权限的
           调用方可以靠反复请求把别人的额度耗尽，配额本身就成了攻击面。
        2. 配额：必须在调用**之前**。调用之后才知道用量，那时 token 已经花掉，
           检查也就没有意义了。
        """
        if route.requires_scope and not principal.has_scope(route.requires_scope):
            raise ModelScopeForbiddenError(route.requires_scope, principal.subject_id)

        if self._quota_policy is None or self._ledger is None:
            return
        grant: QuotaGrant = self._quota_policy.grant_for(principal)
        if not grant:
            return

        now = self._clock()
        for limit in grant.limits:
            used = self._ledger.used(principal.subject_id, limit, now)
            if used >= limit.tokens:
                raise QuotaExceededError(
                    f"主体 {principal.subject_id!r} 超出配额 {limit.name!r}："
                    f"已用 {used} / 上限 {limit.tokens} token",
                    limit_name=limit.name,
                    # 累计口径永不恢复，给 retry_after 会诱导调用方白白重试
                    retry_after=None if limit.is_cumulative else limit.window_seconds,
                    used=used,
                    limit_tokens=limit.tokens,
                )

    def _settle(
        self,
        principal: Principal,
        route: ModelRoute,
        usage: Usage,
        *,
        started: float,
        ok: bool,
    ) -> None:
        """结算：写账本 + 写计量。**全同步**——流式 ``finally`` 里不能 await。"""
        now = self._clock()
        duration = max(0.0, now - started)

        # 注意条件里没有 ok：失败的调用只要报出了 usage 就照样记账。
        # token 已经花掉、供应商也已经收费——不记的话配额会被"故意失败"刷穿。
        # 真正没花钱的场景（异常早于 provider 返回任何 usage）自然就是 0，不进账本。
        if usage.total_tokens > 0 and self._quota_policy and self._ledger:
            grant = self._quota_policy.grant_for(principal)
            # 每档限额各记一条：不同 limit 是不同的账本桶，只记一档会让另一档失效
            for limit in grant.limits:
                self._ledger.record(principal.subject_id, limit.name, usage.total_tokens, now)

        if self._meter is not None:
            self._meter.record_usage(
                "model",
                route.name,  # 记路由名而不是供应商 model_id：账要按「调用方看到的名字」对
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                calls=1,
                duration=duration,
                ok=ok,
                tenant=principal.tenant_id or "",
                user=principal.subject_id,
            )

    async def _astream(
        self,
        route: ModelRoute,
        principal: Principal,
        messages: Sequence[Message],
        options: Dict[str, Any],
    ) -> AsyncIterator[ModelChunk]:
        started = self._clock()
        usage = Usage()
        ok = False
        try:
            # 注意这里不能用 aclosing：provider 的生成器由它自己负责关闭，
            # 我们只保证无论怎么退出都走 finally 结算。
            async for chunk in route.provider.astream(messages, **options):
                # 供应商通常只在最后一个 chunk 给 usage，也可能中间给几次；
                # 取最后一次非空值——全程没有就记 0，不能因此报错。
                if chunk.usage is not None:
                    usage = chunk.usage
                yield chunk
            ok = True
        finally:
            # 三个退出路径都到这里：正常结束 / 调用方 break 或 aclose / provider 抛错。
            # 提前中断时已产生的 usage 依然要记——token 已经花掉了。
            self._settle(principal, route, usage, started=started, ok=ok)

    def __repr__(self) -> str:
        return (
            f"ModelGateway(routes={sorted(self._routes)}, "
            f"quota={'on' if self._quota_policy else 'off'})"
        )
