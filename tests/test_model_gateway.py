"""模型网关测试。逐条对应规格 §8 的 22 项。

用假 provider（``FakeProvider``）而不是 mock 库：这里要验证的是网关的准入与
记账，供应商协议是 ``agentkit/model`` 的事。假 provider 真实实现了
``BaseModelProvider``，所以流式聚合、能力校验这些真实路径都会走到。
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Optional

import pytest

from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import (
    BaseModelProvider,
    ModelChunk,
    ModelTimeoutError,
    Usage,
)
from apexpilot.gateway.model import (
    MemoryQuotaLedger,
    ModelGateway,
    ModelRoute,
    ModelRouteNotFoundError,
    ModelScopeForbiddenError,
    QuotaExceededError,
    QuotaGrant,
    QuotaLimit,
    StaticQuotaPolicy,
    grant_with,
)
from apexpilot.kernel import Meter
from apexpilot.kernel.policy import Principal

# ---------------------------------------------------------------------- 桩


class FakeProvider(BaseModelProvider):
    """可编程的假 provider。

    ``fail_at`` 让第 N 片抛错；``usage_every`` 让每片都带 usage（模拟那些
    边生成边报用量的供应商）。
    """

    def __init__(
        self,
        model_id: str = "fake-1",
        *,
        texts: tuple[str, ...] = ("ok",),
        usage: Usage = Usage(input_tokens=10, output_tokens=5),
        fail_at: Optional[int] = None,
        no_usage: bool = False,
        usage_every: bool = False,
    ) -> None:
        self._model_id = model_id
        self._texts = texts
        self._usage = usage
        self._fail_at = fail_at
        self._no_usage = no_usage
        self._usage_every = usage_every
        self.calls = 0

    @property
    def model_id(self) -> str:
        return self._model_id

    async def _astream(
        self, messages: tuple[Message, ...], *, tools: tuple[Any, ...], **options: Any
    ) -> AsyncIterator[ModelChunk]:
        self.calls += 1
        for index, text in enumerate(self._texts):
            if self._fail_at == index:
                raise RuntimeError("provider 炸了")
            last = index == len(self._texts) - 1
            yield ModelChunk(
                delta_text=text,
                usage=None if self._no_usage or not (last or self._usage_every) else self._usage,
                finish_reason="stop" if last else None,
            )


def who(
    subject: str = "alice",
    tenant: Optional[str] = "acme",
    scopes: tuple[str, ...] = ("model:invoke",),
) -> Principal:
    return Principal(subject_id=subject, tenant_id=tenant, scopes=frozenset(scopes))


class Clock:
    """可推进的时钟：配额窗口测试不能靠 sleep。"""

    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def gateway(
    provider: Optional[FakeProvider] = None,
    *,
    routes: Optional[list[ModelRoute]] = None,
    quota: Optional[StaticQuotaPolicy] = None,
    ledger: Optional[MemoryQuotaLedger] = None,
    meter: Optional[Meter] = None,
    clock: Optional[Clock] = None,
) -> tuple[ModelGateway, FakeProvider, Clock]:
    fake = provider or FakeProvider()
    if routes is None:
        routes = [ModelRoute(name="smart", provider=fake)]
    clk = clock or Clock()
    gw = ModelGateway(
        routes,
        quota_policy=quota,
        ledger=ledger,
        meter=meter,
        clock=clk,
    )
    return gw, fake, clk


HELLO = [Message.user("hi")]


# ---------------------------------------------------------------------- 路由


async def test_route_hit_calls_the_right_provider_1() -> None:
    gw, fake, _ = gateway()
    response = await gw.ainvoke(who(), "smart", HELLO)
    assert fake.calls == 1
    assert response.message.role.value == "assistant"


async def test_unknown_route_raises_with_available_names_2() -> None:
    gw, _, _ = gateway()
    with pytest.raises(ModelRouteNotFoundError) as err:
        await gw.ainvoke(who(), "nope", HELLO)
    assert err.value.requested == "nope"
    assert err.value.available == ("smart",)
    assert "smart" in str(err.value)


async def test_scope_satisfied_passes_3() -> None:
    fake = FakeProvider()
    gw, _, _ = gateway(fake, routes=[ModelRoute("smart", fake, requires_scope="model:invoke")])
    await gw.ainvoke(who(scopes=("model:invoke",)), "smart", HELLO)
    assert fake.calls == 1


async def test_scope_missing_raises_4() -> None:
    fake = FakeProvider()
    gw, _, _ = gateway(fake, routes=[ModelRoute("smart", fake, requires_scope="model:invoke")])
    with pytest.raises(ModelScopeForbiddenError) as err:
        await gw.ainvoke(who(scopes=()), "smart", HELLO)
    assert err.value.required == "model:invoke"


async def test_scope_missing_provider_never_called_5() -> None:
    """证明是前置拦截，不是调完再判。"""
    fake = FakeProvider()
    gw, _, _ = gateway(fake, routes=[ModelRoute("smart", fake, requires_scope="model:invoke")])
    with pytest.raises(ModelScopeForbiddenError):
        await gw.ainvoke(who(scopes=()), "smart", HELLO)
    assert fake.calls == 0


async def test_routes_returns_all_6() -> None:
    a, b = FakeProvider("a"), FakeProvider("b")
    gw, _, _ = gateway(routes=[ModelRoute("a", a), ModelRoute("b", b)])
    assert {route.name for route in gw.routes()} == {"a", "b"}


# ---------------------------------------------------------------------- 配额


async def test_no_policy_means_no_blocking_7() -> None:
    gw, fake, _ = gateway()
    for _ in range(5):
        await gw.ainvoke(who(), "smart", HELLO)
    assert fake.calls == 5
    assert gw.quota_state(who()) == ()


async def test_window_under_limit_passes_8() -> None:
    policy = StaticQuotaPolicy(grant_with(QuotaLimit("daily", 1_000, window_seconds=86_400)))
    gw, _, _ = gateway(quota=policy)
    await gw.ainvoke(who(), "smart", HELLO)  # 用掉 15
    snapshots = gw.quota_state(who())
    assert snapshots[0].used == 15
    assert snapshots[0].remaining == 985


async def test_window_exceeded_retry_after_equals_window_9b() -> None:
    policy = StaticQuotaPolicy(grant_with(QuotaLimit("daily", 10, window_seconds=3_600)))
    gw, _, _ = gateway(quota=policy)
    await gw.ainvoke(who(), "smart", HELLO)  # 15 > 10
    with pytest.raises(QuotaExceededError) as err:
        await gw.ainvoke(who(), "smart", HELLO)
    assert err.value.retry_after == 3_600
    assert err.value.limit_name == "daily"


async def test_cumulative_exceeded_has_no_retry_after_10() -> None:
    policy = StaticQuotaPolicy(grant_with(QuotaLimit("lifetime", 10)))  # 累计
    gw, _, _ = gateway(quota=policy)
    await gw.ainvoke(who(), "smart", HELLO)
    with pytest.raises(QuotaExceededError) as err:
        await gw.ainvoke(who(), "smart", HELLO)
    assert err.value.retry_after is None


async def test_window_ok_but_cumulative_exceeded_still_rejects_11() -> None:
    """两档并存：窗口宽松、累计已满 → 仍然拒绝。

    这条是「两种口径都要」的核心：任一超限即拒，不能只看一档。
    """
    policy = StaticQuotaPolicy(
        grant_with(
            QuotaLimit("daily", 10_000, window_seconds=86_400),
            QuotaLimit("lifetime", 10),
        )
    )
    gw, _, _ = gateway(quota=policy)
    await gw.ainvoke(who(), "smart", HELLO)  # lifetime 15/10 已超
    with pytest.raises(QuotaExceededError) as err:
        await gw.ainvoke(who(), "smart", HELLO)
    assert err.value.limit_name == "lifetime"


async def test_window_slides_and_recovers_12() -> None:
    policy = StaticQuotaPolicy(grant_with(QuotaLimit("daily", 20, window_seconds=3_600)))
    gw, _, clock = gateway(quota=policy)
    await gw.ainvoke(who(), "smart", HELLO)  # 15
    await gw.ainvoke(who(), "smart", HELLO)  # 30 → 超
    with pytest.raises(QuotaExceededError):
        await gw.ainvoke(who(), "smart", HELLO)
    clock.advance(3_601)  # 窗口滑过，两条记录都过期
    await gw.ainvoke(who(), "smart", HELLO)  # 恢复
    assert gw.quota_state(who())[0].used == 15


async def test_subjects_are_isolated_13() -> None:
    policy = StaticQuotaPolicy(grant_with(QuotaLimit("daily", 20, window_seconds=86_400)))
    gw, _, _ = gateway(quota=policy)
    await gw.ainvoke(who("alice"), "smart", HELLO)  # 15
    await gw.ainvoke(who("bob"), "smart", HELLO)  # bob 自己的 15
    assert gw.quota_state(who("alice"))[0].used == 15
    assert gw.quota_state(who("bob"))[0].used == 15
    # alice 再用一次就超（15+15>20 的预检查不出来，因为预检看 15<20；
    # 但下一次 30 就超了），证明两账号不共享额度
    await gw.ainvoke(who("alice"), "smart", HELLO)
    with pytest.raises(QuotaExceededError):
        await gw.ainvoke(who("alice"), "smart", HELLO)
    # bob 不受影响
    await gw.ainvoke(who("bob"), "smart", HELLO)


# ---------------------------------------------------------------------- 记账


async def test_non_stream_writes_ledger_and_meter_14() -> None:
    meter = Meter(max_events=100)
    ledger = MemoryQuotaLedger()
    policy = StaticQuotaPolicy(grant_with(QuotaLimit("daily", 10_000, window_seconds=86_400)))
    gw, _, _ = gateway(quota=policy, ledger=ledger, meter=meter)
    await gw.ainvoke(who(), "smart", HELLO)

    limit = QuotaLimit("daily", 10_000, window_seconds=86_400)
    assert ledger.used("alice", limit, 1_000.0) == 15

    entries = meter.entries()
    assert len(entries) == 1
    assert entries[0].kind == "model"
    assert entries[0].name == "smart"
    assert entries[0].total.calls == 1
    assert entries[0].total.total_tokens == 15


async def test_stream_normal_end_settles_once_15() -> None:
    ledger = MemoryQuotaLedger()
    policy = StaticQuotaPolicy(grant_with(QuotaLimit("daily", 10_000, window_seconds=86_400)))
    fake = FakeProvider(texts=("a", "b", "c"))
    gw, _, _ = gateway(fake, quota=policy, ledger=ledger)

    chunks = [chunk async for chunk in gw.astream(who(), "smart", HELLO)]
    assert "".join(chunk.delta_text for chunk in chunks) == "abc"
    assert ledger.used("alice", QuotaLimit("daily", 0, window_seconds=86_400), 1_000.0) == 15


async def test_stream_break_still_settles_16() -> None:
    """调用方中途 break：已消耗的 token 必须记账，否则配额会被白刷。"""
    ledger = MemoryQuotaLedger()
    policy = StaticQuotaPolicy(grant_with(QuotaLimit("daily", 10_000, window_seconds=86_400)))
    fake = FakeProvider(texts=("a", "b", "c"), usage_every=True)
    gw, _, _ = gateway(fake, quota=policy, ledger=ledger)

    stream = gw.astream(who(), "smart", HELLO)
    await stream.__anext__()
    await stream.aclose()

    assert ledger.used("alice", QuotaLimit("daily", 0, window_seconds=86_400), 1_000.0) == 15


async def test_stream_provider_error_still_settles_17() -> None:
    ledger = MemoryQuotaLedger()
    meter = Meter(max_events=100)
    policy = StaticQuotaPolicy(grant_with(QuotaLimit("daily", 10_000, window_seconds=86_400)))
    fake = FakeProvider(texts=("a", "b", "c"), fail_at=2, usage_every=True)
    gw, _, _ = gateway(fake, quota=policy, ledger=ledger, meter=meter)

    seen: list[str] = []
    with pytest.raises(RuntimeError):
        async for chunk in gw.astream(who(), "smart", HELLO):
            seen.append(chunk.delta_text)

    assert seen == ["a", "b"]  # 已推送的不回收
    assert ledger.used("alice", QuotaLimit("daily", 0, window_seconds=86_400), 1_000.0) == 15
    assert meter.entries()[0].total.failures == 1


async def test_missing_usage_records_zero_without_error_18() -> None:
    ledger = MemoryQuotaLedger()
    policy = StaticQuotaPolicy(grant_with(QuotaLimit("daily", 10_000, window_seconds=86_400)))
    fake = FakeProvider(no_usage=True)
    gw, _, _ = gateway(fake, quota=policy, ledger=ledger)

    response = await gw.ainvoke(who(), "smart", HELLO)
    assert response.usage.total_tokens == 0
    assert ledger.used("alice", QuotaLimit("daily", 0, window_seconds=86_400), 1_000.0) == 0


async def test_recording_then_quota_actually_bites_19() -> None:
    """记账真的影响下一次准入——账本与拦截是同一个数。"""
    policy = StaticQuotaPolicy(grant_with(QuotaLimit("daily", 100, window_seconds=86_400)))
    fake = FakeProvider(usage=Usage(input_tokens=60, output_tokens=40))  # 每次 100
    gw, _, _ = gateway(fake, quota=policy)

    await gw.ainvoke(who(), "smart", HELLO)  # 100/100
    with pytest.raises(QuotaExceededError):
        await gw.ainvoke(who(), "smart", HELLO)
    assert fake.calls == 1


async def test_meter_uses_route_name_not_provider_model_id_20() -> None:
    meter = Meter(max_events=10)
    fake = FakeProvider("vendor/gpt-x")
    gw, _, _ = gateway(fake, routes=[ModelRoute("smart", fake)], meter=meter)
    await gw.ainvoke(who(), "smart", HELLO)

    names = {entry.name for entry in meter.entries()}
    assert names == {"smart"}
    assert not any("vendor" in name for name in names)


# ---------------------------------------------------------------------- 边界


async def test_empty_route_table_21() -> None:
    gw = ModelGateway([])
    assert gw.routes() == ()
    with pytest.raises(ModelRouteNotFoundError) as err:
        await gw.ainvoke(who(), "smart", HELLO)
    assert err.value.available == ()


def test_duplicate_route_name_rejected_at_construction_22() -> None:
    a, b = FakeProvider("a"), FakeProvider("b")
    with pytest.raises(ValueError, match="路由名重复"):
        ModelGateway([ModelRoute("same", a), ModelRoute("same", b)])


# ---------------------------------------------------------------------- 补充


async def test_stream_rejects_before_returning_generator() -> None:
    """准入错误在调用处就抛，不延迟到第一次 anext。

    这条守的是"调用方以为已受理"：async def + yield 的写法会把异常推到
    消费时才发生，中间这段时间调用方已经回了 200。
    """
    fake = FakeProvider()
    gw, _, _ = gateway(fake, routes=[ModelRoute("smart", fake, requires_scope="model:invoke")])
    with pytest.raises(ModelScopeForbiddenError):
        gw.astream(who(scopes=()), "smart", HELLO)
    assert fake.calls == 0


async def test_quota_policy_without_ledger_builds_one() -> None:
    """配了策略但没给账本 → 自动建内存账本，而不是静默失效。"""
    policy = StaticQuotaPolicy(grant_with(QuotaLimit("daily", 1, window_seconds=86_400)))
    gw = ModelGateway([ModelRoute("smart", FakeProvider())], quota_policy=policy)
    await gw.ainvoke(who(), "smart", HELLO)  # 已用 0 < 上限 1 → 放行
    with pytest.raises(QuotaExceededError):  # 已用 15 >= 1 → 拒
        await gw.ainvoke(who(), "smart", HELLO)


def test_quota_limit_validates_inputs() -> None:
    with pytest.raises(ValueError, match="name"):
        QuotaLimit("", 10)
    with pytest.raises(ValueError, match="不能为负"):
        QuotaLimit("d", -1)
    with pytest.raises(ValueError, match="window_seconds"):
        QuotaLimit("d", 10, window_seconds=0)


def test_grant_rejects_duplicate_limit_names() -> None:
    with pytest.raises(ValueError, match="重复"):
        QuotaGrant((QuotaLimit("d", 1), QuotaLimit("d", 2)))


def test_cumulative_ledger_rolls_over_without_unbounded_growth() -> None:
    """累计口径不能随调用次数无限涨内存：超出桶容量后折叠进 rolled。"""
    ledger = MemoryQuotaLedger(max_entries_per_bucket=2)
    limit = QuotaLimit("lifetime", 10**9)
    for index in range(5):
        ledger.record("alice", "lifetime", 10, float(index))
    assert ledger.used("alice", limit, 100.0) == 50


# ------------------------------------------------------- 调用方给的候选序列


class TimeoutProvider(BaseModelProvider):
    """总是超时的 provider；``chunks`` 非空时先吐这些片再超时。"""

    def __init__(self, model_id: str = "slow", *, chunks: tuple[str, ...] = ()) -> None:
        self._model_id = model_id
        self._chunks = chunks
        self.calls = 0

    @property
    def model_id(self) -> str:
        return self._model_id

    async def _astream(
        self, messages: tuple[Message, ...], *, tools: tuple[Any, ...], **options: Any
    ) -> AsyncIterator[ModelChunk]:
        self.calls += 1
        for text in self._chunks:
            yield ModelChunk(delta_text=text, usage=None, finish_reason=None)
        raise ModelTimeoutError("超时")


async def test_ainvoke_over_walks_the_given_chain() -> None:
    """候选序列由宿主排：第一跳炸了要落到第二跳，而不是把异常直接抛给调用方。"""
    primary = TimeoutProvider("a")
    secondary = FakeProvider("b", texts=("second",))
    gw, _, _ = gateway()

    response = await gw.ainvoke_over(
        who(), [ModelRoute("a", primary), ModelRoute("b", secondary)], HELLO
    )

    assert (primary.calls, secondary.calls) == (1, 1)
    assert response.message.text == "second"


async def test_ainvoke_over_accepts_routes_not_registered_in_table() -> None:
    """现造的路由不该为了用这个入口而注册进表——表会随请求增长。"""
    gw, _, _ = gateway()

    await gw.ainvoke_over(who(), [ModelRoute("ephemeral", FakeProvider())], HELLO)

    assert gw.routes() == (gw.route("smart"),)


async def test_ainvoke_over_rejects_empty_chain() -> None:
    gw, _, _ = gateway()

    with pytest.raises(ValueError, match="不能为空"):
        await gw.ainvoke_over(who(), [], HELLO)


async def test_ainvoke_over_rejects_duplicate_names() -> None:
    gw, _, _ = gateway()

    with pytest.raises(ValueError, match="唯一"):
        await gw.ainvoke_over(
            who(),
            [ModelRoute("dup", FakeProvider("a")), ModelRoute("dup", FakeProvider("b"))],
            HELLO,
        )


async def test_astream_over_does_not_switch_route_after_first_chunk() -> None:
    """已经吐给用户的 chunk 收不回来：出片之后只能中断，不能换路由重来。"""
    primary = TimeoutProvider("a", chunks=("one",))
    secondary = FakeProvider("b")
    gw, _, _ = gateway()

    seen = []
    with pytest.raises(Exception):
        async for chunk in gw.astream_over(
            who(), [ModelRoute("a", primary), ModelRoute("b", secondary)], HELLO
        ):
            seen.append(chunk.delta_text)

    assert seen == ["one"]
    assert secondary.calls == 0


async def test_astream_over_raises_before_first_chunk_when_chain_empty() -> None:
    """错误要在调用那一行抛，不能等调用方开始消费才炸。"""
    gw, _, _ = gateway()

    with pytest.raises(ValueError, match="不能为空"):
        gw.astream_over(who(), [], HELLO)
