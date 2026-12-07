"""共享后端 Redis 实现（Q-22）的契约。

用**内存假客户端**测，不依赖真 Redis：本机 CI 不一定有 docker。
假客户端按脚本里的标记分派（``-- apexpilot:token_bucket_take``），
这条约定写在 ``adapters/redis_store.py`` 的常量注释里——改脚本必须同时改这里。

守四件事：

* 键带 ``app_id`` 命名空间，两个 app 互不影响（QA-2）；
* 令牌桶是**原子**的，时间取服务端（假客户端可控时钟，能断言漂移无关）；
* 幂等靠 ``claim/release``，``lock_for`` 明确拒绝（假锁比没锁危险）；
* 后端不可用**报错**，不静默回退内存。
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

import pytest

from apexpilot.adapters.redis_store import (
    RedisBreakerStore,
    RedisBucketStore,
    RedisEventRelay,
    RedisIdempotencyStore,
    RedisNamespace,
    RedisRunControlStore,
    RedisUnavailableError,
)


class _Limit:
    """`RateLimit` 的最小替身（只需要 capacity / refill_per_second）。"""

    def __init__(self, capacity: int, refill_per_second: float = 1.0) -> None:
        self.capacity = capacity
        self.refill_per_second = refill_per_second


class FakeRedis:
    """够用的假 Redis：能满足五个 store 的语义，时钟可控。"""

    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now
        self.values: dict[str, bytes] = {}
        self.hashes: dict[str, dict[str, Any]] = {}
        self.ttls: dict[str, int] = {}
        self.published: list[tuple[str, str]] = []
        self.bucket_state: dict[str, dict[str, float]] = {}

    # ---------------------------------------------------------------- 基础
    def get(self, key: str) -> Optional[bytes]:
        return self.values.get(key)

    def set(
        self,
        key: str,
        value: Any,
        *,
        nx: bool = False,
        px: Optional[int] = None,
    ) -> bool:
        if nx and key in self.values:
            return False
        if isinstance(value, str):
            value = value.encode("utf-8")
        self.values[key] = value
        if px is not None:
            self.ttls[key] = px
        return True

    def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            removed += 1 if self.values.pop(key, None) is not None else 0
            self.hashes.pop(key, None)
            self.bucket_state.pop(key, None)
        return removed

    def hgetall(self, key: str) -> dict:
        return dict(self.hashes.get(key, {}))

    def hset(self, key: str, mapping: Mapping[str, Any]) -> int:
        bucket = self.hashes.setdefault(key, {})
        for field, value in mapping.items():
            bucket[field] = value
        return 1

    def expire(self, key: str, seconds: int) -> bool:
        self.ttls[key] = seconds
        return True

    def scan_iter(self, match: str = "*"):
        prefix = match.split("*")[0]
        for key in list(self.values) + list(self.hashes) + list(self.bucket_state):
            if key.startswith(prefix):
                yield key

    def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, message))
        return 1

    # ---------------------------------------------------------------- 脚本
    def eval(self, script: str, numkeys: int, *args: Any) -> Any:
        if "-- apexpilot:token_bucket_take" in script:
            key, capacity, refill, cost, _ttl = args
            return self._take(str(key), float(capacity), float(refill), float(cost))
        if "-- apexpilot:token_bucket_peek" in script:
            key, capacity, refill = args
            tokens = self._tokens(str(key), float(capacity), float(refill))
            return tokens
        raise AssertionError(f"假客户端不认识这个脚本：{script[:40]}")

    # 与 Lua 同语义：先按服务端时间回填，再扣减
    def _tokens(self, key: str, capacity: float, refill: float) -> float:
        state = self.bucket_state.get(key)
        if state is None:
            return capacity
        delta = max(0.0, self.now - state["last"])
        return min(capacity, state["tokens"] + delta * refill)

    def _take(self, key: str, capacity: float, refill: float, cost: float) -> int:
        tokens = self._tokens(key, capacity, refill)
        allowed = 0
        if tokens >= cost:
            tokens -= cost
            allowed = 1
        self.bucket_state[key] = {"tokens": tokens, "last": self.now}
        return allowed


class _Clock:
    """熔断器的时钟（可注入，不靠 sleep，也不 monkeypatch time.time）。"""

    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _ns(app_id: str = "app-a") -> RedisNamespace:
    return RedisNamespace(app_id)


# ------------------------------------------------------------------ 命名空间
def test_namespace_rejects_empty_app_id() -> None:
    with pytest.raises(ValueError):
        RedisNamespace("")


def test_keys_are_namespaced_by_app_and_tenant() -> None:
    ns = RedisNamespace("app-a")
    assert ns.key("rl", "user-1") == "apexpilot:app-a:-:rl:user-1"
    assert ns.key("rl", "user-1", tenant="t1") == "apexpilot:app-a:t1:rl:user-1"


def test_two_apps_never_share_a_bucket() -> None:
    redis = FakeRedis()
    limit = _Limit(2)
    left = RedisBucketStore(redis, namespace=RedisNamespace("app-a"))
    right = RedisBucketStore(redis, namespace=RedisNamespace("app-b"))

    assert left.take("u1", limit) is True
    assert left.take("u1", limit) is True
    assert left.take("u1", limit) is False  # app-a 用完
    assert right.take("u1", limit) is True  # app-b 不受影响


# ------------------------------------------------------------------ 令牌桶
def test_bucket_allows_capacity_then_denies() -> None:
    redis = FakeRedis()
    store = RedisBucketStore(redis, namespace=_ns())
    limit = _Limit(3, refill_per_second=0.0)

    assert [store.take("u", limit) for _ in range(3)] == [True, True, True]
    assert store.take("u", limit) is False


def test_bucket_refills_by_server_time_not_caller_clock() -> None:
    """``now=`` 参数被忽略：额度回填只看 Redis 的 TIME，副本时钟漂移不影响。"""
    redis = FakeRedis()
    store = RedisBucketStore(redis, namespace=_ns())
    limit = _Limit(2, refill_per_second=1.0)

    assert store.take("u", limit, now=0.0) is True
    assert store.take("u", limit, now=0.0) is True
    assert store.take("u", limit, now=0.0) is False

    redis.now += 1.0  # 服务端时间前进 1 秒 → 回填 1 个令牌
    assert store.take("u", limit, now=0.0) is True


def test_peek_does_not_consume() -> None:
    redis = FakeRedis()
    store = RedisBucketStore(redis, namespace=_ns())
    limit = _Limit(2, refill_per_second=0.0)

    assert store.peek("u", limit) == 2.0
    store.take("u", limit)
    assert store.peek("u", limit) == 1.0
    assert store.peek("u", limit) == 1.0  # 再看一次不变


# ------------------------------------------------------------------ 幂等
def test_idempotency_claim_is_exclusive() -> None:
    redis = FakeRedis()
    store = RedisIdempotencyStore(redis, namespace=_ns())

    assert store.claim("req-1", ttl=60) is True
    assert store.claim("req-1", ttl=60) is False  # 别人在跑


def test_idempotency_release_frees_the_slot() -> None:
    redis = FakeRedis()
    store = RedisIdempotencyStore(redis, namespace=_ns())

    assert store.claim("req-1", ttl=60) is True
    store.release("req-1")
    assert store.claim("req-1", ttl=60) is True


def test_idempotency_value_roundtrip() -> None:
    redis = FakeRedis()
    store = RedisIdempotencyStore(redis, namespace=_ns())

    assert store.get("req-1") is None
    store.put("req-1", {"ok": True}, ttl=30)
    assert store.get("req-1") == {"ok": True}
    store.drop("req-1")
    assert store.get("req-1") is None


def test_idempotency_rejects_cross_process_locks() -> None:
    """返回一个进程内锁对象等于给调用方一个假锁，必须显式拒绝。"""
    store = RedisIdempotencyStore(FakeRedis(), namespace=_ns())
    with pytest.raises(NotImplementedError):
        store.lock_for("req-1")
    with pytest.raises(NotImplementedError):
        store.async_lock_for("req-1")


# ------------------------------------------------------------------ 取消信号
def test_cancel_signal_is_visible_across_instances() -> None:
    redis = FakeRedis()
    writer = RedisRunControlStore(redis, namespace=_ns())
    reader = RedisRunControlStore(redis, namespace=_ns())  # 模拟另一个副本

    assert reader.cancel_requested("run-1") is None
    writer.request_cancel("run-1", reason="user")
    assert reader.cancel_requested("run-1") == {"reason": "user"}

    writer.clear("run-1")
    assert reader.cancel_requested("run-1") is None


# ------------------------------------------------------------------ 熔断
def test_breaker_opens_after_threshold_then_half_opens() -> None:
    clock = _Clock()
    breaker = RedisBreakerStore(
        FakeRedis(),
        namespace=_ns(),
        failure_threshold=2,
        open_seconds=5.0,
        clock=clock,
    )

    assert breaker.state("m1") == "closed"
    breaker.on_failure("m1")
    assert breaker.state("m1") == "closed"
    breaker.on_failure("m1")
    assert breaker.state("m1") == "open"

    clock.now += 6.0  # 过了 open_seconds → 半开（放一个探测请求）
    assert breaker.state("m1") == "half_open"


def test_breaker_success_resets() -> None:
    breaker = RedisBreakerStore(FakeRedis(), namespace=_ns(), failure_threshold=1)

    breaker.on_failure("m1")
    assert breaker.state("m1") == "open"
    breaker.on_success("m1")
    assert breaker.state("m1") == "closed"


# ------------------------------------------------------------------ 事件中继
def test_relay_publish_is_exception_safe() -> None:
    class _Broken(FakeRedis):
        def publish(self, channel: str, message: str) -> int:
            raise RuntimeError("redis 挂了")

    relay = RedisEventRelay(_Broken(), namespace=_ns())
    relay.publish({"seq": 1})  # 不能抛：发布失败不能拖垮业务链路


def test_relay_publishes_json_to_app_channel() -> None:
    redis = FakeRedis()
    relay = RedisEventRelay(redis, namespace=_ns("app-a"))
    relay.publish({"seq": 7})

    channel, payload = redis.published[-1]
    assert channel == "app-a:events"
    assert '"seq": 7' in payload


def test_relay_requires_pubsub_capable_client() -> None:
    relay = RedisEventRelay(FakeRedis(), namespace=_ns())
    with pytest.raises(RedisUnavailableError):
        relay.subscribe(lambda payload: None)


def test_connect_without_redis_extra_tells_you_what_to_install() -> None:
    from apexpilot.adapters.redis_store import connect

    try:
        import redis  # noqa: F401
    except ModuleNotFoundError:
        with pytest.raises(RedisUnavailableError) as excinfo:
            connect("redis://localhost:6379/0")
        assert "apexpilot-framework[redis]" in str(excinfo.value)
    else:  # pragma: no cover - 装了 redis 的环境
        with pytest.raises(RedisUnavailableError):
            connect("")


# ---------------------------------------------------------------- 与模型网关对接
def test_redis_breaker_plugs_into_model_gateway() -> None:
    """``RedisBreakerStore`` 能被 ``ModelGateway`` 直接用：多副本共享熔断真的接得上。

    这条不能只靠 store 自己的单测。网关原来只认异步 ``acquire(now=...)``，而 Redis
    实现是同步 ``state()``——两边签名对不上时，熔断会「配了但不生效」，而且**没有任何
    报错**，正是最难查的那一类。
    """
    import asyncio

    from apexpilot.agentkit.message import Message
    from apexpilot.agentkit.model import BaseModelProvider, ModelChunk, ModelTimeoutError
    from apexpilot.gateway.model import (
        BreakerOpenError,
        BreakerPolicy,
        ModelGateway,
        ModelRoute,
    )
    from apexpilot.kernel.policy import Principal

    class Broken(BaseModelProvider):
        def __init__(self) -> None:
            self.calls = 0

        @property
        def model_id(self) -> str:
            return "vendor/broken"

        async def _astream(self, messages, *, tools, **options):
            self.calls += 1
            raise ModelTimeoutError("超时")
            yield ModelChunk(delta_text="")  # 只为让它成为 async generator

    fake = FakeRedis()
    store = RedisBreakerStore(
        fake,
        namespace=_ns(),
        failure_threshold=2,
        open_seconds=5.0,
        clock=lambda: fake.now,  # 熔断时间与假客户端同源，才能推进
    )
    provider = Broken()
    gateway = ModelGateway(
        [
            ModelRoute(
                "smart",
                provider,
                breaker=BreakerPolicy(failure_threshold=2, open_seconds=5.0),
            )
        ],
        breaker_store=store,
    )
    principal = Principal(subject_id="alice", scopes=frozenset({"model:invoke"}))

    async def run() -> None:
        for _ in range(2):
            with pytest.raises(ModelTimeoutError):
                await gateway.ainvoke(principal, "smart", [Message.user("hi")])
        assert provider.calls == 2

        with pytest.raises(BreakerOpenError):
            await gateway.ainvoke(principal, "smart", [Message.user("hi")])
        assert provider.calls == 2  # 熔断打开后一次都不触网

        # 过了 open_seconds：半开，但探测位只能被一个调用抢到
        fake.now += 6
        assert store.acquire("vendor/broken") == "half_open"
        assert store.acquire("vendor/broken") == "open"  # 探测位已被占 → 其它副本仍快速失败
        store.release("vendor/broken")
        assert store.acquire("vendor/broken") == "half_open"

    asyncio.run(run())
