"""模型网关的韧性层：重试 / 降级 / 熔断（Q-15）。

三件事共用一条调用链，所以放在同一模块——单独实现任何一件都会在交叉点上错一次：

- **重试 × 流式**：已经吐出 chunk 再重试 → 前端收到两段不连续的文本。所以「已产出
  chunk」之后一律不重试、不降级，抛 ``stream_interrupted``。
- **重试 × 计量**：重试 3 次记 3 次用量 → 账单翻倍。中间态不记账，只记最终那一次。
- **降级 × 配额**：降级绕开配额 → 配额形同虚设。每一跳都重新预检。
- **降级 × 熔断**：降级链每一跳各自独立熔断状态，不做全局熔断。

交叉语义的全表见 ``docs/实施/P3-模型网关增强规格.md`` §5。

设计上刻意做的三件"不做"：

1. 不做**自动挑一个能用的 provider**——降级只沿显式链（``ModelRoute.fallbacks``），
   否则配额与成本不可预测。
2. 不做**全局熔断**——键是 ``provider.model_id``，一个模型挂不牵连其他模型。
3. 默认**不开**：``RetryPolicy.max_attempts`` 默认 0、``ModelRoute`` 默认无链无熔断，
   不配任何策略时行为与没有本模块完全一致（裁决原则 2：默认行为不变）。
"""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, FrozenSet, Optional, Protocol

from ...agentkit.model import (
    ModelCapabilityError,
    ModelContextOverflowError,
    ModelRateLimitedError,
    ModelTimeoutError,
)

__all__ = (
    "RETRY_CONNECTION",
    "RETRY_CONTENT_FILTERED",
    "RETRY_CONTEXT_OVERFLOW",
    "RETRY_INVALID_REQUEST",
    "RETRY_RATE_LIMITED",
    "RETRY_SERVER_ERROR",
    "RETRY_TIMEOUT",
    "RETRY_UNKNOWN",
    "RETRYABLE_KINDS",
    "BreakerPolicy",
    "BreakerState",
    "BreakerStore",
    "MemoryBreakerStore",
    "RetryPolicy",
    "SleepFunc",
    "breaker_key",
    "classify_error",
    "default_sleep",
)

# ---------------------------------------------------------------- 错误分类
# 这几个字符串既是 ``RetryPolicy.retry_on`` 的取值，也是报错与日志里的分类名。
# 用字符串而不是异常类：供应商适配层各有各的异常类型，网关不该认识它们，
# 只需要知道"这次失败属于哪一类"。
RETRY_TIMEOUT = "timeout"
RETRY_CONNECTION = "connection"
RETRY_RATE_LIMITED = "rate_limited"
RETRY_SERVER_ERROR = "server_error"
RETRY_INVALID_REQUEST = "invalid_request"
RETRY_CONTENT_FILTERED = "content_filtered"
RETRY_CONTEXT_OVERFLOW = "context_overflow"
RETRY_UNKNOWN = "unknown"

#: 只有这四类允许重试。参数写错、内容被过滤、上下文超长重试一万次也是同样的结果，
#: 反而会把配额与时间烧光。
RETRYABLE_KINDS: FrozenSet[str] = frozenset(
    {RETRY_TIMEOUT, RETRY_CONNECTION, RETRY_RATE_LIMITED, RETRY_SERVER_ERROR}
)

_ALL_KINDS: FrozenSet[str] = RETRYABLE_KINDS | {
    RETRY_INVALID_REQUEST,
    RETRY_CONTENT_FILTERED,
    RETRY_CONTEXT_OVERFLOW,
    RETRY_UNKNOWN,
}


def classify_error(exc: BaseException) -> str:
    """把一次调用失败归类成上面八种之一。

    判断顺序有讲究：**先看我们的约定类型，再看供应商给的 ``status``/``code``**。
    反过来的话，一个 ``ModelCapabilityError`` 恰好带了 ``status_code=400`` 就会被
    归成 ``invalid_request``——结果一样（都不重试），但报错分类会在面板上错位。
    """
    if isinstance(exc, ModelRateLimitedError):
        return RETRY_RATE_LIMITED
    if isinstance(exc, ModelTimeoutError):
        return RETRY_TIMEOUT
    if isinstance(exc, ModelContextOverflowError):
        return RETRY_CONTEXT_OVERFLOW
    if isinstance(exc, ModelCapabilityError):
        # 工具不被支持、参数越界——都是"调用方或配置写错了"，重试不会变好
        return RETRY_INVALID_REQUEST

    code = getattr(exc, "code", None) or getattr(exc, "error_code", None)
    if isinstance(code, str) and code in _ALL_KINDS:
        return code

    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(exc, "status", None)
    if isinstance(status, int) and not isinstance(status, bool):
        if status == 429:
            return RETRY_RATE_LIMITED
        if status >= 500:
            return RETRY_SERVER_ERROR
        return RETRY_INVALID_REQUEST

    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return RETRY_TIMEOUT
    if isinstance(exc, (ConnectionError, OSError)):
        # OSError 覆盖 socket 层（连接被重置、DNS 失败）；这些是"网络抖了一下"
        return RETRY_CONNECTION

    return RETRY_UNKNOWN


# ---------------------------------------------------------------- 重试
@dataclass(frozen=True)
class RetryPolicy:
    """重试策略。``max_attempts=0`` 表示**不重试**（默认，一个字节都不改现有行为）。

    注意 ``max_attempts`` 是"重试几次"而不是"总共几次"：``max_attempts=3`` 意味着
    首发 1 次 + 重试 3 次 = 最多 4 次真实调用。规格 T2 的断言按这个口径写。
    """

    max_attempts: int = 0
    base_delay: float = 0.5
    max_delay: float = 8.0
    jitter: str = "full"
    retry_on: FrozenSet[str] = RETRYABLE_KINDS
    respect_retry_after: bool = True

    def __post_init__(self) -> None:
        if self.max_attempts < 0:
            raise ValueError("RetryPolicy.max_attempts 不能为负：负数会被理解成「永远重试」")
        if self.base_delay < 0 or self.max_delay < 0:
            raise ValueError("退避时间不能为负")
        if self.base_delay > self.max_delay:
            raise ValueError("base_delay 不能大于 max_delay：首次退避就被截断，配置是矛盾的")
        if self.jitter not in ("full", "equal", "none"):
            raise ValueError(f"jitter 只支持 full/equal/none，当前 {self.jitter!r}")
        unknown = set(self.retry_on) - _ALL_KINDS
        if unknown:
            # 拼错的分类名会让"重试"静默失效——那是最难查的一类配置错误
            raise ValueError(f"retry_on 含未知分类 {sorted(unknown)}：可用 {sorted(_ALL_KINDS)}")
        if set(self.retry_on) - RETRYABLE_KINDS:
            # 允许写进来（方便表达"我确实不想重试限流"），但不可重试的三类写进来
            # 只会误导人。构造期拒绝比上线后猜行为便宜。
            bad = sorted(set(self.retry_on) - RETRYABLE_KINDS)
            raise ValueError(f"retry_on 含永久性失败分类 {bad}：这些重试一万次也不会成功")

    def matches(self, kind: str) -> bool:
        return kind in self.retry_on

    def delay_for(self, attempt: int, *, retry_after: Optional[float] = None) -> float:
        """第 ``attempt`` 次重试前该等多久（``attempt`` 从 1 开始）。

        供应商给了 ``retry_after`` 就以它为准（规格 §3.1），但仍受 ``max_delay``
        封顶——否则一次 429 说"60 秒后再来"能把请求挂一分钟，比直接失败更糟。
        """
        if self.respect_retry_after and retry_after is not None:
            return max(0.0, min(float(retry_after), self.max_delay))
        raw = self.base_delay * (2 ** max(0, attempt - 1))
        capped = min(raw, self.max_delay)
        if self.jitter == "none":
            return capped
        if self.jitter == "equal":
            # 半数固定 + 半数随机：集群不会同时醒来，也不会全挤在最后时刻
            return capped / 2 + random.uniform(0, capped / 2)
        return random.uniform(0, capped)


# ---------------------------------------------------------------- 熔断
class BreakerState(str, Enum):
    """三态。用 ``str`` 枚举是为了直接进 JSON/日志而不需要翻译层。"""

    CLOSED = "closed"
    HALF_OPEN = "half_open"
    OPEN = "open"


@dataclass(frozen=True)
class BreakerPolicy:
    """熔断阈值。键由网关算（``provider.model_id``），所以这里不含 key。"""

    failure_threshold: int = 5
    window_seconds: float = 60.0
    open_seconds: float = 30.0
    half_open_max_calls: int = 1

    def __post_init__(self) -> None:
        if self.failure_threshold < 1:
            raise ValueError("failure_threshold 至少为 1：0 会让第一次调用就被判熔断")
        if self.window_seconds <= 0 or self.open_seconds <= 0:
            raise ValueError("窗口与打开时长必须为正")
        if self.half_open_max_calls < 1:
            raise ValueError("half_open_max_calls 至少为 1：0 会让熔断永不恢复")


class BreakerStore(Protocol):
    """熔断状态存储。

    **为什么是 ``acquire`` 而不是规格里的 ``state``**：并发请求读 ``state()`` 会同时
    看到 ``half_open``，于是一次探测变成 N 次——熔断就白做了。``acquire`` 是
    "读状态 + 占探测位"一步完成。多副本必须共享同一个实现（Q-22 的 Redis 版）。

    所有方法都收 ``now``：时钟由网关注入，存储保持纯函数，测试不用睡真实秒数。
    """

    async def acquire(self, key: str, *, now: float) -> BreakerState:
        """返回当前状态；``HALF_OPEN`` 表示本次已占到一个探测位。"""
        ...

    async def on_success(self, key: str, *, now: float) -> None: ...

    async def on_failure(self, key: str, *, now: float) -> None: ...

    async def release(self, key: str, *, now: float) -> None:
        """探测位未定论地结束（取消、超时未归类）——归还名额，不算失败。"""
        ...


@dataclass
class _Cell:
    """单个 key 的状态。``opened_at`` 非空即表示处于 open/半开窗口。"""

    failures: list[float]
    opened_at: Optional[float] = None
    probes: int = 0


class MemoryBreakerStore:
    """进程内实现。

    只适合单副本：多副本时每个进程各熔一段，整体失效时间变成 N×``open_seconds``。
    多副本请换 Redis 实现（``apexpilot.adapters.redis_store`` 里同一接口）。
    """

    __slots__ = ("_cells", "_policy")

    def __init__(self, policy: BreakerPolicy) -> None:
        self._policy = policy
        self._cells: Dict[str, _Cell] = {}

    def _cell(self, key: str) -> _Cell:
        cell = self._cells.get(key)
        if cell is None:
            cell = _Cell(failures=[])
            self._cells[key] = cell
        return cell

    def _trim(self, cell: _Cell, now: float) -> None:
        """丢掉窗口外的失败记录。

        不 trim 的话"上个月失败过 5 次"会让今天的第一次失败就触发熔断——
        阈值就变成了一次性永久状态。
        """
        horizon = now - self._policy.window_seconds
        if cell.failures and cell.failures[0] < horizon:
            cell.failures = [t for t in cell.failures if t >= horizon]

    async def acquire(self, key: str, *, now: float) -> BreakerState:
        cell = self._cell(key)
        if cell.opened_at is None:
            self._trim(cell, now)
            return BreakerState.CLOSED
        if now - cell.opened_at < self._policy.open_seconds:
            return BreakerState.OPEN
        # 过了打开时长：放探测请求进去，但只放 half_open_max_calls 个
        if cell.probes >= self._policy.half_open_max_calls:
            return BreakerState.OPEN
        cell.probes += 1
        return BreakerState.HALF_OPEN

    async def on_success(self, key: str, *, now: float) -> None:
        cell = self._cell(key)
        cell.failures.clear()
        cell.opened_at = None
        cell.probes = max(0, cell.probes - 1)

    async def on_failure(self, key: str, *, now: float) -> None:
        cell = self._cell(key)
        cell.probes = max(0, cell.probes - 1)
        if cell.opened_at is not None:
            # 半开探测失败：重新计时，继续拒绝——这正是"还没好"的表达
            cell.opened_at = now
            return
        cell.failures.append(now)
        self._trim(cell, now)
        if len(cell.failures) >= self._policy.failure_threshold:
            cell.opened_at = now
            cell.failures.clear()

    async def release(self, key: str, *, now: float) -> None:
        cell = self._cell(key)
        cell.probes = max(0, cell.probes - 1)

    # ------------------------------------------------------------------ 观测
    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        """给面板/doctor 看的只读快照（不含失败时刻明细，避免面板被时间戳淹没）。"""
        return {
            key: {
                "state": (
                    BreakerState.CLOSED.value
                    if cell.opened_at is None
                    else BreakerState.OPEN.value
                ),
                "failures": len(cell.failures),
                "opened_at": cell.opened_at,
                "probes": cell.probes,
            }
            for key, cell in self._cells.items()
        }


# ---------------------------------------------------------------- 退避时钟
async def default_sleep(delay: float) -> None:
    """默认退避。测试注入 no-op，避免为了验证退避真睡 8 秒。"""
    if delay > 0:
        await asyncio.sleep(delay)


SleepFunc = Callable[[float], Awaitable[None]]


def breaker_key(provider: Any) -> str:
    """熔断键：``provider.model_id``。

    不把路由名拼进去：两条路由指向同一个供应商模型时，一个挂就是两个都挂，
    分开统计只会让两条路由各自"攒够 5 次"才熔，等于把阈值放大一倍。
    """
    model_id = getattr(provider, "model_id", None)
    if isinstance(model_id, str) and model_id:
        return model_id
    # 没有 model_id 的 provider 是坏实现，但熔断不该因此崩掉整个网关
    return f"{type(provider).__name__}@{id(provider):x}"

