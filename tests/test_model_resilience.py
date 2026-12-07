"""韧性层测试（Q-15）：重试 / 降级 / 熔断。

逐条对应 ``docs/实施/P3-模型网关增强规格.md`` §8 的 T1–T7，外加"默认行为不变"
的反向断言——那条比任何正向用例都重要：没有它，某天有人把默认策略改成
``max_attempts=3``，全量测试依然全绿，而线上所有调用都开始变慢三倍。

不睡真实秒数：退避用注入的 ``sleep`` 记录，熔断时间用可推进的 ``Clock``。
"""

from __future__ import annotations

from typing import Any, AsyncIterator, List, Optional

import pytest

from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import (
    BaseModelProvider,
    ModelCapabilityError,
    ModelChunk,
    ModelRateLimitedError,
    ModelTimeoutError,
    Usage,
)
from apexpilot.gateway.model import (
    BreakerOpenError,
    MemoryQuotaLedger,
    ModelGateway,
    ModelRoute,
    QuotaExceededError,
    QuotaLimit,
    RetryExhaustedError,
    StaticQuotaPolicy,
    StreamInterruptedError,
    grant_with,
)
from apexpilot.gateway.model.resilience import (
    RETRYABLE_KINDS,
    BreakerPolicy,
    BreakerState,
    MemoryBreakerStore,
    RetryPolicy,
    breaker_key,
    classify_error,
)
from apexpilot.kernel import Meter
from apexpilot.kernel.policy import Principal


# ---------------------------------------------------------------------- 桩
class FakeProvider(BaseModelProvider):
    """可编程 provider：前 ``fail_times`` 次调用抛 ``exc``，之后正常。

    ``fail_at_chunk`` 是流式专用——"已经吐了 N 片再炸"是重试语义里最危险的分支，
    必须能精确构造出来。
    """

    def __init__(
        self,
        model_id: str = "fake-1",
        *,
        texts: tuple[str, ...] = ("ok",),
        fail_times: int = 0,
        exc: Optional[BaseException] = None,
        fail_at_chunk: Optional[int] = None,
        chunk_exc: Optional[BaseException] = None,
    ) -> None:
        self._model_id = model_id
        self._texts = texts
        self._fail_times = fail_times
        self._exc = exc or RuntimeError("provider 炸了")
        self._fail_at_chunk = fail_at_chunk
        self._chunk_exc = chunk_exc or RuntimeError("流到一半炸了")
        self.calls = 0

    @property
    def model_id(self) -> str:
        return self._model_id

    async def _astream(
        self, messages: tuple[Message, ...], *, tools: tuple[Any, ...], **options: Any
    ) -> AsyncIterator[ModelChunk]:
        self.calls += 1
        if self.calls <= self._fail_times:
            raise self._exc
        for index, text in enumerate(self._texts):
            if self._fail_at_chunk == index:
                raise self._chunk_exc
            last = index == len(self._texts) - 1
            yield ModelChunk(
                delta_text=text,
                usage=Usage(input_tokens=10, output_tokens=5) if last else None,
                finish_reason="stop" if last else None,
            )


def who(scopes: tuple[str, ...] = ("model:invoke",)) -> Principal:
    return Principal(subject_id="alice", tenant_id="acme", scopes=frozenset(scopes))


class Clock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Sleeps:
    """记录退避时长，不真的睡。"""

    def __init__(self) -> None:
        self.calls: List[float] = []

    async def __call__(self, delay: float) -> None:
        self.calls.append(delay)


HELLO = [Message.user("hi")]


def make(
    *routes: ModelRoute,
    clock: Optional[Clock] = None,
    meter: Optional[Meter] = None,
    ledger: Optional[MemoryQuotaLedger] = None,
    quota: Optional[StaticQuotaPolicy] = None,
    store: Optional[MemoryBreakerStore] = None,
) -> tuple[ModelGateway, Clock, Sleeps]:
    clk = clock or Clock()
    sleeps = Sleeps()
    gw = ModelGateway(
        routes,
        clock=clk,
        meter=meter,
        ledger=ledger,
        quota_policy=quota,
        breaker_store=store,
        sleep=sleeps,
    )
    return gw, clk, sleeps


# ---------------------------------------------------------------------- T1
async def test_t1_primary_fails_backup_succeeds_and_usage_follows_backup() -> None:
    """降级成功后，计量只有一条、记在实际执行成功的路由上。

    如果按"请求的路由"记账，账面上主路由会一直有量——而它一次都没调通，
    成本对不上，也看不出主路由一直坏着。
    """
    primary = FakeProvider("p", fail_times=99, exc=ModelTimeoutError("超时"))
    backup = FakeProvider("b")
    meter = Meter(max_events=100)
    gw, _, _ = make(
        ModelRoute(name="smart", provider=primary, fallbacks=("safe",)),
        ModelRoute(name="safe", provider=backup),
        meter=meter,
    )

    response = await gw.ainvoke(who(), "smart", HELLO)

    assert response.message.text == "ok"
    assert primary.calls == 1 and backup.calls == 1
    # 计费口径：meter 里有两条 entry，但**只有备用路由那条有 token 用量**——
    # 主路由 1 次失败、0 token。这就是「重试/降级不让账单翻倍」的可验证形态；
    # 失败留痕但不能有量，否则账面上会凭空多出一笔从未发生的成本。
    by_name = {e.name: e.total for e in meter.entries()}
    assert set(by_name) == {"smart", "safe"}
    assert by_name["safe"].total_tokens == 15
    assert by_name["safe"].failures == 0
    assert by_name["smart"].total_tokens == 0
    assert by_name["smart"].failures == 1


# ---------------------------------------------------------------------- T2
async def test_t2_retry_exhausted_after_max_attempts() -> None:
    """``max_attempts=3`` = 首发 1 次 + 重试 3 次 = 4 次真实调用。"""
    fake = FakeProvider(fail_times=99, exc=ModelTimeoutError("超时"))
    gw, _, sleeps = make(
        ModelRoute(name="smart", provider=fake, retry=RetryPolicy(max_attempts=3, jitter="none")),
    )

    with pytest.raises(RetryExhaustedError) as info:
        await gw.ainvoke(who(), "smart", HELLO)

    assert fake.calls == 4
    assert info.value.attempted == 4
    assert isinstance(info.value.last_error, ModelTimeoutError)
    # 退避递增且封顶：0.5 / 1.0 / 2.0（base=0.5，jitter=none）
    assert sleeps.calls == [0.5, 1.0, 2.0]


# ---------------------------------------------------------------------- T3
async def test_t3_invalid_request_is_never_retried() -> None:
    """参数写错重试一万次也是同样的错，只会把配额和时间烧光。"""
    fake = FakeProvider(fail_times=99, exc=ModelCapabilityError("不支持 tools"))
    gw, _, sleeps = make(
        ModelRoute(name="smart", provider=fake, retry=RetryPolicy(max_attempts=5)),
    )

    with pytest.raises(ModelCapabilityError):
        await gw.ainvoke(who(), "smart", HELLO)

    assert fake.calls == 1
    assert sleeps.calls == []


# ---------------------------------------------------------------------- T4
async def test_t4_stream_failing_after_chunks_is_not_retried() -> None:
    """已经吐了 2 片再炸：抛 stream_interrupted，且**只**调了一次 provider。"""
    fake = FakeProvider(texts=("a", "b", "c"), fail_at_chunk=2)
    gw, _, _ = make(
        ModelRoute(name="smart", provider=fake, retry=RetryPolicy(max_attempts=3)),
    )

    seen: List[str] = []
    with pytest.raises(StreamInterruptedError) as info:
        async for chunk in gw.astream(who(), "smart", HELLO):
            seen.append(chunk.delta_text)

    assert seen == ["a", "b"]  # 已推送的不回收
    assert fake.calls == 1  # 不重试
    assert info.value.chunks == 2
    assert info.value.code == "stream_interrupted"
    assert info.value.resume_hint == "restart"


async def test_t4b_stream_failing_before_any_chunk_is_retried() -> None:
    """一片都没吐时重试对外无感知——这是允许重试的唯一流式场景。"""
    fake = FakeProvider(texts=("a", "b"), fail_at_chunk=0, chunk_exc=ModelTimeoutError("超时"))
    gw, _, _ = make(
        ModelRoute(name="smart", provider=fake, retry=RetryPolicy(max_attempts=1, jitter="none")),
    )

    # 第一次在第 0 片炸（produced==0 → 允许重试），第二次同样炸在第 0 片，
    # 重试用尽 → retry_exhausted。关键断言是"确实重试了"（calls==2），
    # 且没有因为「已出 chunk」而提前转成 stream_interrupted。
    with pytest.raises(RetryExhaustedError):
        async for _ in gw.astream(who(), "smart", HELLO):
            pass

    assert fake.calls == 2


# ---------------------------------------------------------------------- T5
async def test_t5_breaker_opens_after_threshold_and_stops_calling() -> None:
    """连续 5 次失败 → open；第 6 次直接 breaker_open，**不触网**。"""
    fake = FakeProvider(fail_times=99, exc=ModelTimeoutError("超时"))
    policy = BreakerPolicy(failure_threshold=5, window_seconds=60, open_seconds=30)
    store = MemoryBreakerStore(policy)
    gw, _, _ = make(
        ModelRoute(
            name="smart",
            provider=fake,
            breaker=policy,
        ),
        store=store,
    )

    for _ in range(5):
        with pytest.raises(ModelTimeoutError):
            await gw.ainvoke(who(), "smart", HELLO)
    assert fake.calls == 5

    with pytest.raises(BreakerOpenError) as info:
        await gw.ainvoke(who(), "smart", HELLO)

    assert fake.calls == 5  # 第 6 次一次都没调
    assert info.value.code == "breaker_open"
    assert info.value.retry_after == 30


# ---------------------------------------------------------------------- T6
async def test_t6_half_open_probe_closes_the_breaker() -> None:
    """``open_seconds`` 后放一个探测，成功即恢复。"""
    fake = FakeProvider(fail_times=5, exc=ModelTimeoutError("超时"))
    policy = BreakerPolicy(failure_threshold=5, window_seconds=60, open_seconds=30)
    store = MemoryBreakerStore(policy)
    gw, clock, _ = make(ModelRoute(name="smart", provider=fake, breaker=policy), store=store)

    for _ in range(5):
        with pytest.raises(ModelTimeoutError):
            await gw.ainvoke(who(), "smart", HELLO)

    # 还在冷却期内：直接拒绝
    with pytest.raises(BreakerOpenError):
        await gw.ainvoke(who(), "smart", HELLO)
    assert fake.calls == 5

    clock.advance(31)
    response = await gw.ainvoke(who(), "smart", HELLO)  # 第 6 次调用成功（fake 已 x 5 次）

    assert response.message.text == "ok"
    assert fake.calls == 6
    # 恢复后 key 回到 closed
    state = await store.acquire(breaker_key(fake), now=clock())
    assert state is BreakerState.CLOSED


# ---------------------------------------------------------------------- T7
async def test_t7_failover_cannot_bypass_quota() -> None:
    """降级跳也要过配额：超额时抛 quota_exceeded，且备用 provider 一次都不调。"""
    primary = FakeProvider("p", fail_times=99, exc=ModelTimeoutError("超时"))
    backup = FakeProvider("b")
    ledger = MemoryQuotaLedger()
    policy = StaticQuotaPolicy(grant_with(QuotaLimit("daily", 5, window_seconds=86_400)))
    clock = Clock()
    gw, _, _ = make(
        ModelRoute(name="smart", provider=primary, fallbacks=("safe",)),
        ModelRoute(name="safe", provider=backup),
        meter=None,
        ledger=ledger,
        quota=policy,
        clock=clock,
    )
    # 先把额度记满（模拟同一主体当天已用尽）
    ledger.record("alice", "daily", 5, clock())

    with pytest.raises(QuotaExceededError):
        await gw.ainvoke(who(), "smart", HELLO)

    assert primary.calls == 0  # 首跳预检就拦下了，没到网络
    assert backup.calls == 0


# ------------------------------------------------------- 默认行为不变（反向）
async def test_default_policy_is_a_single_call_and_raw_error() -> None:
    """不配任何策略 = 今天的行为：调一次、抛原始异常、不睡、不降级。"""
    fake = FakeProvider(fail_times=99, exc=ModelTimeoutError("超时"))
    gw, _, sleeps = make(ModelRoute(name="smart", provider=fake))

    with pytest.raises(ModelTimeoutError):  # 原样抛出，不是 retry_exhausted
        await gw.ainvoke(who(), "smart", HELLO)

    assert fake.calls == 1
    assert sleeps.calls == []


async def test_default_stream_error_is_raw() -> None:
    """没配韧性时，流式中断抛的仍是供应商原始异常（宿主现有 catch 不会失效）。"""
    fake = FakeProvider(texts=("a", "b", "c"), fail_at_chunk=2)
    gw, _, _ = make(ModelRoute(name="smart", provider=fake))

    with pytest.raises(RuntimeError):
        async for _ in gw.astream(who(), "smart", HELLO):
            pass
    assert fake.calls == 1


# --------------------------------------------------------------- 装配期校验
def test_fallback_to_unknown_route_fails_at_assembly_time() -> None:
    fake = FakeProvider()
    with pytest.raises(ValueError, match="不在路由表里"):
        ModelGateway([ModelRoute(name="smart", provider=fake, fallbacks=("nope",))])


def test_fallback_cycle_fails_at_assembly_time() -> None:
    a = FakeProvider("a")
    b = FakeProvider("b")
    with pytest.raises(ValueError, match="成环"):
        ModelGateway(
            [
                ModelRoute(name="a", provider=a, fallbacks=("b",)),
                ModelRoute(name="b", provider=b, fallbacks=("a",)),
            ]
        )


def test_self_fallback_rejected() -> None:
    fake = FakeProvider()
    with pytest.raises(ValueError, match="不能把自己列进"):
        ModelRoute(name="smart", provider=fake, fallbacks=("smart",))


def test_retry_policy_rejects_permanent_failures() -> None:
    with pytest.raises(ValueError, match="永久性失败"):
        RetryPolicy(max_attempts=1, retry_on=frozenset({"timeout", "content_filtered"}))


def test_retry_policy_rejects_unknown_kind() -> None:
    with pytest.raises(ValueError, match="未知分类"):
        RetryPolicy(max_attempts=1, retry_on=frozenset({"tmeout"}))  # 拼错


# ------------------------------------------------------------------ 分类表
@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (ModelTimeoutError("t"), "timeout"),
        (ModelRateLimitedError("r", retry_after=3), "rate_limited"),
        (ModelCapabilityError("c"), "invalid_request"),
        (ConnectionResetError(), "connection"),
        (TimeoutError(), "timeout"),
        (RuntimeError("?"), "unknown"),
    ],
)
def test_classify_error(exc: BaseException, expected: str) -> None:
    assert classify_error(exc) == expected
    if expected != "unknown":
        assert expected in RETRYABLE_KINDS or expected == "invalid_request"


def test_classify_by_status_code() -> None:
    class Http(Exception):
        def __init__(self, status_code: int) -> None:
            super().__init__("http")
            self.status_code = status_code

    assert classify_error(Http(503)) == "server_error"
    assert classify_error(Http(429)) == "rate_limited"
    assert classify_error(Http(400)) == "invalid_request"


def test_respect_retry_after_is_capped_by_max_delay() -> None:
    policy = RetryPolicy(max_attempts=1, base_delay=0.5, max_delay=8.0)
    assert policy.delay_for(1, retry_after=60) == 8.0  # 不因供应商说 60s 就挂一分钟
    assert policy.delay_for(1, retry_after=2) == 2.0
