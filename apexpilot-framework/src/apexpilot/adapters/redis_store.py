"""Redis 版的共享实现（Q-22，extras：``apexpilot[redis]``）。

**为什么放在 SDK 里**：多副本下"进程内状态"等于"错的状态"。限流令牌桶、幂等占位、
取消信号、熔断计数、事件中继这五类语义一旦各宿主自己写，最容易写错的原子性就被复制 N 份。

三条硬约束：

1. **零依赖不破**：本模块 import 时不碰 ``redis``；只有 :func:`connect` 才惰性 import。
   没装 extras 时 ``import apexpilot.adapters.redis_store`` 必须成功。
2. **键必须带命名空间**：``apexpilot:{app_id}:{tenant}:{kind}:{rest}``。``app_id`` 为空直接报错——
   一进程多实例（QA-2）时回退到固定前缀会让两个 app 抢同一个令牌桶。
3. **不静默降级**：Redis 不可用就抛错，**不回退内存实现**。混算比报错糟得多（它不可见）。

时间一律取 **Redis 服务端的 TIME**（令牌桶脚本里用 ``redis.call('TIME')``）：
各副本本地时钟漂移会让同一批请求被重复放行。
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable, Iterator, Mapping, Optional, Protocol, runtime_checkable

from ..kernel.storage import StorageNotConfiguredError

__all__ = (
    "RedisUnavailableError",
    "RedisClient",
    "RedisNamespace",
    "RedisBucketStore",
    "RedisIdempotencyStore",
    "RedisRunControlStore",
    "RedisBreakerStore",
    "RedisEventRelay",
    "connect",
)


class RedisUnavailableError(StorageNotConfiguredError):
    """Redis 后端不可用。**不要**捕获它去降级到内存实现。"""


@runtime_checkable
class RedisClient(Protocol):
    """只声明我们真正用到的方法（子集足够，便于用假的客户端测）。

    生产用 ``redis.Redis``；测试用内存假实现。两者都满足本协议即可。
    """

    def get(self, key: str) -> Optional[bytes]: ...
    def set(self, key: str, value: Any, *, nx: bool = False, px: Optional[int] = None) -> bool: ...
    def delete(self, *keys: str) -> int: ...
    def hgetall(self, key: str) -> dict: ...
    def hset(self, key: str, mapping: Mapping[str, Any]) -> int: ...
    def expire(self, key: str, seconds: int) -> bool: ...
    def eval(self, script: str, numkeys: int, *args: Any) -> Any: ...
    def publish(self, channel: str, message: str) -> int: ...


#: 令牌桶脚本。**注意**：测试里的假客户端按本脚本的标记分派，改动这里要同步改测试。
#: 时间取 ``redis.call('TIME')`` 而不是调用方传进来的本地时间——时钟漂移会让额度泄漏。
_TAKE_SCRIPT = """
-- apexpilot:token_bucket_take
local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local refill = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
local ttl = tonumber(ARGV[4])
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
local data = redis.call('HMGET', key, 'tokens', 'last')
local tokens = tonumber(data[1])
local last = tonumber(data[2])
if tokens == nil then tokens = capacity; last = now end
local delta = now - last
if delta < 0 then delta = 0 end
tokens = math.min(capacity, tokens + delta * refill)
local allowed = 0
if tokens >= cost then tokens = tokens - cost; allowed = 1 end
redis.call('HMSET', key, 'tokens', tokens, 'last', now)
redis.call('EXPIRE', key, ttl)
return allowed
"""

_PEEK_SCRIPT = """
-- apexpilot:token_bucket_peek
local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local refill = tonumber(ARGV[2])
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
local data = redis.call('HMGET', key, 'tokens', 'last')
local tokens = tonumber(data[1])
local last = tonumber(data[2])
if tokens == nil then return capacity end
local delta = now - last
if delta < 0 then delta = 0 end
return math.min(capacity, tokens + delta * refill)
"""


class RedisNamespace:
    """键命名空间。**独立的类**而不是随手拼字符串：命名不一致会让隔离静默失效。"""

    __slots__ = ("app_id", "_prefix")

    def __init__(self, app_id: str, *, prefix: str = "apexpilot") -> None:
        if not app_id or not str(app_id).strip():
            raise ValueError(
                "app_id 不能为空：共享后端的所有键都按 app 隔离，"
                "回退到固定前缀会让同进程的多个 app 抢同一个令牌桶"
            )
        self.app_id = str(app_id)
        self._prefix = prefix

    def key(self, kind: str, *parts: Any, tenant: Optional[str] = None) -> str:
        tenant_part = tenant or "-"
        tail = ":".join(str(part) for part in parts)
        base = f"{self._prefix}:{self.app_id}:{tenant_part}:{kind}"
        return f"{base}:{tail}" if tail else base

    def pattern(self, kind: str) -> str:
        return f"{self._prefix}:{self.app_id}:*:{kind}:*"


# ---------------------------------------------------------------- 令牌桶
class RedisBucketStore:
    """``gateway/ratelimit`` 的 ``BucketStore`` 实现（多副本安全）。"""

    __slots__ = ("_redis", "_ns", "_clock")

    def __init__(self, redis: RedisClient, *, namespace: RedisNamespace) -> None:
        self._redis = redis
        self._ns = namespace

    def take(self, key: str, limit: Any, *, now: Optional[float] = None) -> bool:
        """取一个令牌。``now`` 参数被忽略——时间取服务端的，避免副本间漂移。"""
        allowed = self._redis.eval(
            _TAKE_SCRIPT,
            1,
            self._ns.key("rl", key),
            limit.capacity,
            limit.refill_per_second,
            1,
            max(1, int(getattr(limit, "window_seconds", 0) or 60)),
        )
        return bool(int(allowed))

    def peek(self, key: str, limit: Any, *, now: Optional[float] = None) -> float:
        raw = self._redis.eval(
            _PEEK_SCRIPT,
            1,
            self._ns.key("rl", key),
            limit.capacity,
            limit.refill_per_second,
        )
        return float(raw or 0.0)

    def reset(self, key: Optional[str] = None) -> None:
        if key is None:
            for found in self._scan(self._ns.pattern("rl")):
                self._redis.delete(found)
            return
        self._redis.delete(self._ns.key("rl", key))

    def keys(self) -> tuple[str, ...]:
        return tuple(self._scan(self._ns.pattern("rl")))

    # 只用于测试与运维；生产批量清理由宿主按前缀执行
    def _scan(self, pattern: str) -> Iterator[str]:
        scanner = getattr(self._redis, "scan_iter", None)
        if scanner is None:  # 假客户端可能不实现
            return iter(())
        return scanner(match=pattern)


# ---------------------------------------------------------------- 幂等
class RedisIdempotencyStore:
    """跨进程幂等。

    **协议修正**（见共享后端规格 §2.1）：``threading.Lock`` / ``asyncio.Lock`` 不可能跨进程，
    所以跨进程互斥用 :meth:`claim` / :meth:`release`（``SET NX PX``），
    ``lock_for`` / ``async_lock_for`` 只保留给同进程内的调用方使用。
    """

    __slots__ = ("_redis", "_ns")

    def __init__(self, redis: RedisClient, *, namespace: RedisNamespace) -> None:
        self._redis = redis
        self._ns = namespace

    def _key(self, key: str) -> str:
        return self._ns.key("idem", key)

    def claim(self, key: str, *, ttl: float) -> bool:
        """原子抢占。``True`` 表示抢到（后续执行），``False`` 表示别人在跑或已完成。"""
        if ttl <= 0:
            raise ValueError("ttl 必须为正")
        return bool(
            self._redis.set(self._key(key), b"1", nx=True, px=max(1, int(ttl * 1000)))
        )

    def release(self, key: str) -> None:
        """释放占位。**失败也要调用**，否则 key 会等到 TTL 才散。"""
        self._redis.delete(self._key(key))

    def get(self, key: str) -> Optional[Any]:
        raw = self._redis.get(self._key(key))
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        if raw == "1":
            return None  # 只是占位，还没有结果
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            return None

    def put(self, key: str, value: Any, *, ttl: float) -> None:
        payload = json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")
        self._redis.set(self._key(key), payload, px=max(1, int(ttl * 1000)))

    def drop(self, key: str) -> None:
        self._redis.delete(self._key(key))

    def lock_for(self, key: str) -> threading.Lock:  # pragma: no cover - 仅同进程
        raise NotImplementedError(
            "跨进程互斥请用 claim()/release()；lock_for() 只对进程内实现有意义"
        )

    def async_lock_for(self, key: str) -> Any:  # pragma: no cover - 仅同进程
        raise NotImplementedError(
            "跨进程互斥请用 claim()/release()；async_lock_for() 只对进程内实现有意义"
        )


# ---------------------------------------------------------------- 取消信号
class RedisRunControlStore:
    """执行取消信号（Q-19）。跨副本可见：A 副本发起，B 副本里的运行能收到。"""

    __slots__ = ("_redis", "_ns", "_ttl")

    def __init__(
        self, redis: RedisClient, *, namespace: RedisNamespace, ttl: float = 3600.0
    ) -> None:
        self._redis = redis
        self._ns = namespace
        self._ttl = ttl

    def request_cancel(self, run_id: str, *, reason: str = "") -> None:
        self._redis.set(
            self._ns.key("run", run_id),
            json.dumps({"reason": reason}).encode("utf-8"),
            px=max(1, int(self._ttl * 1000)),
        )

    def cancel_requested(self, run_id: str) -> Optional[Mapping[str, Any]]:
        """返回取消请求的载荷；没有请求则 ``None``。执行方在每个协作点调它。"""
        raw = self._redis.get(self._ns.key("run", run_id))
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            return {"reason": ""}

    def clear(self, run_id: str) -> None:
        self._redis.delete(self._ns.key("run", run_id))


# ---------------------------------------------------------------- 熔断
class RedisBreakerStore:
    """熔断状态（Q-15）。键 = ``provider:model``，一个模型挂不牵连其他模型。"""

    __slots__ = ("_redis", "_ns", "_open_seconds", "_threshold", "_clock")

    def __init__(
        self,
        redis: RedisClient,
        *,
        namespace: RedisNamespace,
        failure_threshold: int = 5,
        open_seconds: float = 30.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._redis = redis
        self._ns = namespace
        self._threshold = failure_threshold
        self._open_seconds = open_seconds
        # 时钟可注入：测试不能靠 sleep，也不能去 monkeypatch time.time
        self._clock = clock

    def _key(self, key: str) -> str:
        return self._ns.key("brk", key)

    def _probe_key(self, key: str) -> str:
        return self._ns.key("brkprobe", key)

    def acquire(self, key: str) -> str:
        """读状态，并在半开期**原子地**占一个探测位（网关用的就是这个）。

        为什么不能只用 ``state()``：多个副本同时读到 ``half_open`` 会各自发一次探测，
        一次探测变成 N 次——熔断的"快速失败"就失效了。这里用 Redis 的 ``SET NX``
        抢一个短 TTL 的占位键，抢不到就仍按 ``open`` 处理。
        """
        current = self.state(key)
        if current != "half_open":
            return current
        grabbed = self._redis.set(
            self._probe_key(key), "1", nx=True, px=int(self._open_seconds * 1000)
        )
        return "half_open" if grabbed else "open"

    def release(self, key: str) -> None:
        """探测未定论地结束（取消 / 超时未归类）：归还探测位，不记失败。"""
        self._redis.delete(self._probe_key(key))

    def state(self, key: str) -> str:
        data = self._redis.hgetall(self._key(key)) or {}
        opened_at = data.get(b"opened_at") or data.get("opened_at")
        if opened_at:
            opened = float(opened_at)
            if self._clock() - opened < self._open_seconds:
                return "open"
            return "half_open"
        return "closed"

    def on_success(self, key: str) -> None:
        self._redis.delete(self._key(key), self._probe_key(key))

    def on_failure(self, key: str) -> None:
        raw = self._redis.hgetall(self._key(key)) or {}
        failures = int(raw.get(b"failures") or raw.get("failures") or 0) + 1
        mapping: dict[str, Any] = {"failures": failures}
        if failures >= self._threshold:
            mapping["opened_at"] = self._clock()
        self._redis.hset(self._key(key), mapping)
        self._redis.expire(self._key(key), int(self._open_seconds * 4))
        # 探测位随失败一起释放：半开期失败的探测要立刻允许下一个（等下一个窗口）
        self._redis.delete(self._probe_key(key))


# ---------------------------------------------------------------- 事件中继
class RedisEventRelay:
    """跨进程事件中继（``gateway/event`` 的 ``EventRelay`` 协议实现）。

    ``publish`` 失败不抛（协议要求）；``subscribe`` 起一个守护线程——它只转发，
    不消费：``handler`` 必须非阻塞，否则会把 pubsub 线程堵住。
    """

    __slots__ = ("_redis", "_ns", "_channel", "_thread", "_stop", "_handler", "_closed")

    def __init__(self, redis: RedisClient, *, namespace: RedisNamespace) -> None:
        self._redis = redis
        self._ns = namespace
        self._channel = f"{namespace.app_id}:events"
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._handler: Optional[Callable[[str], None]] = None
        self._closed = False

    def publish(self, event: Any) -> None:
        payload = (
            event
            if isinstance(event, str)
            else json.dumps(event, ensure_ascii=False, default=str)
        )
        try:
            self._redis.publish(self._channel, payload)
        except Exception:  # noqa: BLE001 - 发布失败不能抛给业务链路
            return

    def subscribe(self, handler: Callable[[str], None]) -> None:
        """登记 handler 并起后台转发线程（幂等：重复调用只起一个）。"""
        if handler is None:
            raise ValueError("handler 不能为空")
        self._handler = handler
        if self._thread is not None:
            return
        pubsub_factory = getattr(self._redis, "pubsub", None)
        if pubsub_factory is None:
            raise RedisUnavailableError(
                "当前 Redis 客户端不支持 pubsub()：跨进程事件中继需要它。"
                "生产请用 redis.Redis；测试请用实现了 pubsub 的假客户端。"
            )
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, args=(pubsub_factory(),), name="apexpilot-relay", daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        self._closed = True
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2.0)
            self._thread = None

    # ------------------------------------------------------------------ 内部
    def _loop(self, pubsub: Any) -> None:
        try:
            pubsub.subscribe(self._channel)
            while not self._stop.is_set():
                message = pubsub.get_message(timeout=0.5)
                if not message:
                    continue
                handler = self._handler
                if handler is None:
                    continue
                payload = message.get("data")
                if isinstance(payload, bytes):
                    payload = payload.decode("utf-8")
                try:
                    handler(payload)
                except Exception:  # noqa: BLE001 - handler 出问题不能拖垮中继
                    continue
        finally:
            try:
                pubsub.close()
            except Exception:  # noqa: BLE001
                pass


def connect(url: str, **kwargs: Any) -> RedisClient:
    """惰性建立 Redis 连接。

    没装 ``apexpilot[redis]`` 时抛 :class:`RedisUnavailableError`（而不是 ModuleNotFoundError），
    错误里写清该装哪个 extra——这是"未装 extras 也能 import"的兑现方式。
    """
    try:
        import redis  # noqa: PLC0415 - 延迟导入，保证未装 extras 时 import 本模块不炸
    except ModuleNotFoundError as exc:
        raise RedisUnavailableError(
            "缺少 redis 依赖：装 extras 即可 —— pip install 'apexpilot-framework[redis]'"
        ) from exc
    if not url:
        raise RedisUnavailableError("Redis url 不能为空")
    return redis.Redis.from_url(url, decode_responses=False, **kwargs)
