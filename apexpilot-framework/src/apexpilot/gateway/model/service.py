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

import inspect
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Dict, Iterable, Optional, Sequence, Tuple

from ...agentkit.message import Message
from ...agentkit.model import ModelChunk, ModelProvider, ModelResponse, Usage
from ...kernel.metering import Meter
from ...kernel.policy import Principal
from .errors import (
    BreakerOpenError,
    ModelGatewayError,
    ModelRouteNotFoundError,
    ModelScopeForbiddenError,
    QuotaExceededError,
    RetryExhaustedError,
    StreamInterruptedError,
)
from .provider import GatewayProvider
from .quota import MemoryQuotaLedger, QuotaGrant, QuotaLedger, QuotaPolicy
from .resilience import (
    RETRYABLE_KINDS,
    BreakerPolicy,
    BreakerState,
    BreakerStore,
    MemoryBreakerStore,
    RetryPolicy,
    SleepFunc,
    breaker_key,
    classify_error,
    default_sleep,
)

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
    #: 显式降级链：本路由失败后按顺序尝试这些路由。空 = 不降级（默认）。
    fallbacks: Tuple[str, ...] = ()
    #: 重试策略。``None`` = 不重试（默认，与没有韧性层时完全一致）。
    retry: Optional[RetryPolicy] = None
    #: 熔断策略。``None`` = 不熔断（默认）。
    breaker: Optional[BreakerPolicy] = None

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("ModelRoute.name 不能为空：调用方按它选模型")
        if self.provider is None or not callable(getattr(self.provider, "astream", None)):
            raise TypeError(f"路由 {self.name!r} 的 provider 必须实现 astream()")
        if self.name in self.fallbacks:
            # 自己降级到自己 = 死循环，而且运行期表现是"重试了 N 次还是同一个错"
            raise ValueError(f"路由 {self.name!r} 不能把自己列进 fallbacks")
        if len(set(self.fallbacks)) != len(self.fallbacks):
            raise ValueError(f"路由 {self.name!r} 的 fallbacks 有重复项：{self.fallbacks}")
        if self.retry is not None and not isinstance(self.retry, RetryPolicy):
            raise TypeError(f"路由 {self.name!r} 的 retry 必须是 RetryPolicy")
        if self.breaker is not None and not isinstance(self.breaker, BreakerPolicy):
            raise TypeError(f"路由 {self.name!r} 的 breaker 必须是 BreakerPolicy")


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

    __slots__ = (
        "_breaker_store",
        "_clock",
        "_ledger",
        "_max_hops",
        "_meter",
        "_quota_policy",
        "_routes",
        "_sleep",
    )

    def __init__(
        self,
        routes: Iterable[ModelRoute],
        *,
        quota_policy: Optional[QuotaPolicy] = None,
        ledger: Optional[QuotaLedger] = None,
        meter: Optional[Meter] = None,
        clock: Optional[Callable[[], float]] = None,
        breaker_store: Optional[BreakerStore] = None,
        sleep: Optional[SleepFunc] = None,
        max_failover_hops: int = 3,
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
        self._sleep: SleepFunc = sleep or default_sleep
        # 任一路由开了熔断却没有共享存储时，自动建内存存储——配额那个坑（策略配了
        # 但不生效）不能在这里重演。单副本够用；多副本要显式传 Redis 实现。
        if breaker_store is None and any(r.breaker is not None for r in table.values()):
            first = next(r.breaker for r in table.values() if r.breaker is not None)
            breaker_store = MemoryBreakerStore(first)  # type: ignore[arg-type]
        self._breaker_store = breaker_store
        if max_failover_hops < 1:
            raise ValueError("max_failover_hops 至少为 1：0 会让降级完全失效")
        self._max_hops = max_failover_hops
        self._validate_fallbacks()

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

    def breaker_state(self) -> Dict[str, Any]:
        """熔断器只读快照（面板 / ``apex doctor`` 用）。

        只对内存实现有内容：其它实现没有标准快照接口，返回空字典而不是编一个——
        面板显示"没有数据"比显示一个假的 ``closed`` 安全得多。
        """
        snapshot = getattr(self._breaker_store, "snapshot", None)
        if callable(snapshot):
            return snapshot()
        return {}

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
        """非流式调用：路由 → 准入 → 熔断 → 重试/降级 → 结算。"""
        chain = self._chain(model)
        # 首跳的准入在调用方那一行就抛（保持原有语义：拿到异常即未被受理）
        self._precheck(principal, chain[0])
        return await self._ainvoke_chain(chain, principal, messages, options)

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
        chain = self._chain(model)
        self._precheck(principal, chain[0])
        return self._astream_chain(chain, principal, messages, options)

    async def ainvoke_over(
        self,
        principal: Principal,
        chain: Sequence[ModelRoute],
        messages: Sequence[Message],
        **options: Any,
    ) -> ModelResponse:
        """按**调用方给定的候选序列**做非流式调用，准入与结算仍在本层。

        与 :meth:`ainvoke` 的分工：那边按路由名展开 ``fallbacks``（装配期的静态链），
        这里收下宿主已经排好的序列。差别在于「选哪个模型」——按能力过滤、按最近失败
        回避、按租户套餐挑档，这些是宿主的业务策略，SDK 不该替它决定；而准入、重试、
        熔断、记账对任何序列都是同一套，所以留在这里。

        序列里的路由不必登记在路由表里：它们通常是宿主按请求现造的。不要为了用这个
        入口把它们注册进表——那会让路由表随请求增长。
        """
        routes = self._explicit_chain(chain)
        self._precheck(principal, routes[0])
        return await self._ainvoke_chain(routes, principal, messages, options)

    def astream_over(
        self,
        principal: Principal,
        chain: Sequence[ModelRoute],
        messages: Sequence[Message],
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        """按调用方给定的候选序列做流式调用。

        做成普通函数返回异步生成器，理由同 :meth:`astream`：路由为空、没权限、超配额
        这些错误必须在 ``gateway.astream_over(...)`` 那一行就抛，不能等调用方开始消费。
        """
        routes = self._explicit_chain(chain)
        self._precheck(principal, routes[0])
        return self._astream_chain(routes, principal, messages, options)

    def _explicit_chain(self, chain: Sequence[ModelRoute]) -> Tuple[ModelRoute, ...]:
        """校验调用方给的候选序列。"""
        routes = tuple(chain)
        if not routes:
            raise ValueError("候选序列不能为空：空链会让调用方拿到一个没有失败原因的失败")
        names = [route.name for route in routes]
        if len(set(names)) != len(names):
            # 同名两跳在日志里分不清是哪一跳炸的，计量也会被合并
            raise ValueError(f"候选序列的路由名必须唯一，当前为 {names}")
        return routes

    # ------------------------------------------------------------------ 韧性
    def _chain(self, name: str) -> Tuple[ModelRoute, ...]:
        """把路由 + 它的 ``fallbacks`` 展成一条候选序列（首个是主路由）。

        深度优先展开而不是只取第一条：``fallbacks=("b", "c")`` 的自然语义是
        "b 也不行就试 c"。上限 ``max_failover_hops`` 防的是"链写得太长"——
        真实的降级链超过三跳基本等于没有降级，只是把失败拖长。
        """
        chain: list[ModelRoute] = []
        seen: set[str] = set()

        def walk(current: str) -> None:
            if current in seen or len(chain) >= self._max_hops:
                return
            seen.add(current)
            # 用 route() 而不是直接查表：未知路由要抛 model_not_found 并带上可用名，
            # 直接查表只会给调用方一个裸 KeyError
            route = self.route(current)
            chain.append(route)
            for nxt in route.fallbacks:
                walk(nxt)

        walk(name)
        return tuple(chain)

    def _validate_fallbacks(self) -> None:
        """装配期检查降级链：目标存在、不成环。

        留到运行期才发现的话，报错会出现在一次真实用户请求里，而错误信息是
        ``KeyError``——排查起点离配置差了十万八千里。
        """
        for route in self._routes.values():
            for target in route.fallbacks:
                if target not in self._routes:
                    raise ValueError(
                        f"路由 {route.name!r} 的降级目标 {target!r} 不在路由表里："
                        f"可用 {sorted(self._routes)}"
                    )

        visiting: set[str] = set()
        done: set[str] = set()

        def walk(name: str, path: Tuple[str, ...]) -> None:
            if name in done:
                return
            if name in visiting:
                raise ValueError(f"降级链成环：{' → '.join((*path, name))}")
            visiting.add(name)
            for nxt in self._routes[name].fallbacks:
                walk(nxt, (*path, name))
            visiting.discard(name)
            done.add(name)

        for name in self._routes:
            walk(name, ())

    def _failoverable(self, exc: BaseException) -> bool:
        """这次失败值不值得换一条路由再试。

        只有"网络/供应商这一侧出了问题"才值得：参数写错、上下文超长、内容被过滤
        换谁调都是同样的结果，只会把备用路由的配额也烧掉。
        """
        return classify_error(exc) in RETRYABLE_KINDS

    @staticmethod
    async def _call_breaker(func: Any, key: str, *, now: float) -> Any:
        """调用熔断存储，同步/异步实现都接受。

        同步实现（``adapters.redis_store.RedisBreakerStore``）自己持时钟，签名里没有
        ``now``，所以先用关键字试、``TypeError`` 再退回位置参数。两套签名共存是刻意的：
        内存实现要注入时钟（测试不能睡真实秒数），Redis 实现要取服务端时间。
        """
        try:
            result = func(key, now=now)
        except TypeError:
            result = func(key)
        if inspect.isawaitable(result):
            result = await result
        return result

    async def _breaker_acquire(self, route: ModelRoute) -> Tuple[BreakerState, Optional[float]]:
        """熔断闸门。返回 ``(state, retry_after)``；``OPEN`` 时**不触网**。"""
        if route.breaker is None or self._breaker_store is None:
            return (BreakerState.CLOSED, None)
        store: Any = self._breaker_store
        # acquire() 会占探测位；只有 state() 的老实现也能用（半开期并发会略宽）
        func = getattr(store, "acquire", None) or getattr(store, "state", None)
        if func is None:
            return (BreakerState.CLOSED, None)
        raw = await self._call_breaker(func, breaker_key(route.provider), now=self._clock())
        state = raw if isinstance(raw, BreakerState) else BreakerState(str(raw))
        if state is BreakerState.OPEN:
            # 保守给一个"整个打开时长"当提示：精确剩余时间要存储反查，收益不抵复杂度
            return (state, route.breaker.open_seconds)
        return (state, None)

    async def _breaker_result(self, route: ModelRoute, *, ok: bool) -> None:
        if route.breaker is None or self._breaker_store is None:
            return
        store: Any = self._breaker_store
        func = getattr(store, "on_success" if ok else "on_failure", None)
        if func is None:  # pragma: no cover - 坏实现不该让业务调用失败
            return
        await self._call_breaker(func, breaker_key(route.provider), now=self._clock())

    async def _ainvoke_chain(
        self,
        chain: Tuple[ModelRoute, ...],
        principal: Principal,
        messages: Sequence[Message],
        options: Dict[str, Any],
    ) -> ModelResponse:
        """沿降级链逐跳尝试，**每一跳都重新预检**（降级不能绕开配额）。"""
        last: Optional[BaseException] = None
        for index, route in enumerate(chain):
            if index > 0:
                self._precheck(principal, route)
            state, retry_after = await self._breaker_acquire(route)
            if state is BreakerState.OPEN:
                last = BreakerOpenError(route.name, retry_after=retry_after)
                continue

            started = self._clock()
            try:
                response = await self._ainvoke_with_retry(route, messages, options)
            except RetryExhaustedError as exc:
                # 重试中间态一概不记账，只结算"最后一次真实调用"这一条
                exc_usage = exc.usage if exc.usage is not None else Usage()
                self._settle(principal, route, exc_usage, started=started, ok=False)
                last = exc
                continue
            except Exception as exc:
                self._settle(principal, route, Usage(), started=started, ok=False)
                if index < len(chain) - 1 and self._failoverable(exc):
                    last = exc
                    continue
                raise
            self._settle(principal, route, response.usage, started=started, ok=True)
            return response

        if last is None:  # 理论上不可达：链至少有一跳
            raise ModelGatewayError("降级链为空")
        raise last

    async def _ainvoke_with_retry(
        self,
        route: ModelRoute,
        messages: Sequence[Message],
        options: Dict[str, Any],
    ) -> ModelResponse:
        """单跳内的重试循环。

        默认（``retry is None``）**只调一次**，失败时抛出**原始异常**——不能包成
        ``RetryExhaustedError``，否则宿主现有的 ``except ModelTimeoutError`` 会全部失效。
        """
        policy = route.retry
        attempts = 1 + (policy.max_attempts if policy is not None else 0)
        for attempt in range(1, attempts + 1):
            try:
                response = await route.provider.ainvoke(messages, **options)
            except Exception as exc:
                kind = classify_error(exc)
                if kind in RETRYABLE_KINDS:
                    # 只把"供应商这一侧坏了"计入熔断；参数写错不算它不健康
                    await self._breaker_result(route, ok=False)
                retryable = (
                    policy is not None and kind in policy.retry_on and attempt < attempts
                )
                if not retryable:
                    if attempt > 1:
                        raise RetryExhaustedError(
                            route.name, attempted=attempt, last_error=exc
                        ) from exc
                    raise
                await self._sleep(
                    policy.delay_for(  # type: ignore[union-attr]
                        attempt, retry_after=getattr(exc, "retry_after", None)
                    )
                )
            else:
                await self._breaker_result(route, ok=True)
                return response

        raise RetryExhaustedError(route.name, attempted=attempts)  # pragma: no cover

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

    async def _astream_chain(
        self,
        chain: Tuple[ModelRoute, ...],
        principal: Principal,
        messages: Sequence[Message],
        options: Dict[str, Any],
    ) -> AsyncIterator[ModelChunk]:
        """流式版本的降级链：每跳各自结算，已出 chunk 后绝不换路由。"""
        last: Optional[BaseException] = None
        for index, route in enumerate(chain):
            if index > 0:
                self._precheck(principal, route)
            state, retry_after = await self._breaker_acquire(route)
            if state is BreakerState.OPEN:
                last = BreakerOpenError(route.name, retry_after=retry_after)
                continue

            started = self._clock()
            usage = Usage()
            ok = False
            produced = 0
            try:
                async for chunk in self._astream_route(route, messages, options):
                    # 供应商通常只在最后一个 chunk 给 usage，也可能中间给几次；
                    # 取最后一次非空值——全程没有就记 0，不能因此报错。
                    if chunk.usage is not None:
                        usage = chunk.usage
                    produced += 1
                    yield chunk
                ok = True
            except Exception as exc:
                last = exc
                if isinstance(exc, StreamInterruptedError):
                    # 已经吐过 chunk：重试会让前端拼出两段不连续的文本，直接失败
                    raise
                if produced and index < len(chain) - 1:
                    # 这一跳已经出过片就不许换路：换了下游会收到两段不连续的文本。
                    # 是否换路的判断只能在这一层做——单跳内部不知道后面还有没有候选。
                    raise StreamInterruptedError(
                        route.name, chunks=produced, kind=classify_error(exc)
                    ) from exc
                if index < len(chain) - 1 and (
                    isinstance(exc, RetryExhaustedError) or self._failoverable(exc)
                ):
                    continue
                raise
            finally:
                # 四个退出路径都到这里：正常结束 / 调用方 break 或 aclose /
                # provider 抛错 / 降级换路。提前中断时已产生的 usage 依然要记。
                self._settle(principal, route, usage, started=started, ok=ok)
            if ok:
                return

        if last is None:  # pragma: no cover
            raise ModelGatewayError("降级链为空")
        raise last

    async def _astream_route(
        self,
        route: ModelRoute,
        messages: Sequence[Message],
        options: Dict[str, Any],
    ) -> AsyncIterator[ModelChunk]:
        """单跳内的流式重试。

        **只有还没产出任何 chunk 时才能重试**：一旦 yield 过，重来一次就等于让
        调用方收到两段不连续的文本。这条约束放在这里而不是调用方，是因为调用方
        拿不到"已经生成了几个 chunk"这个信息。
        """
        policy = route.retry
        attempts = 1 + (policy.max_attempts if policy is not None else 0)
        for attempt in range(1, attempts + 1):
            produced = 0
            try:
                async for chunk in route.provider.astream(messages, **options):
                    produced += 1
                    yield chunk
            except Exception as exc:
                kind = classify_error(exc)
                if kind in RETRYABLE_KINDS:
                    await self._breaker_result(route, ok=False)
                if produced:
                    # 已产出 chunk：重试/降级都会让前端拼出两段不连续的文本，直接失败。
                    # 但只在"确实配了韧性"时才改错误类型——没配策略的宿主今天 catch 的
                    # 是供应商原始异常，换成 stream_interrupted 会让它的错误处理全部失效。
                    if policy is not None or route.fallbacks:
                        raise StreamInterruptedError(
                            route.name, chunks=produced, kind=kind
                        ) from exc
                    raise
                if policy is not None and kind in policy.retry_on and attempt < attempts:
                    await self._sleep(
                        policy.delay_for(
                            attempt, retry_after=getattr(exc, "retry_after", None)
                        )
                    )
                    continue
                if attempt > 1:
                    raise RetryExhaustedError(
                        route.name, attempted=attempt, last_error=exc
                    ) from exc
                raise
            else:
                await self._breaker_result(route, ok=True)
                return

    def __repr__(self) -> str:
        resilient = [r.name for r in self._routes.values() if r.retry or r.breaker or r.fallbacks]
        return (
            f"ModelGateway(routes={sorted(self._routes)}, "
            f"quota={'on' if self._quota_policy else 'off'}, "
            f"resilience={resilient or 'off'})"
        )
