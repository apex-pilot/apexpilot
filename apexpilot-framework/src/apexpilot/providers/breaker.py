"""单个 provider 的熔断包装。

## 这个模块解决什么

``FallbackProvider`` 负责「某个候选挂了就换下一个」，但「换下一个」的前提是
**先发现它挂了**——没有熔断时，每个请求都要先把超时/连接错误等一遍才轮到下一个
候选。候选端点整体下线时，这段等待是纯粹的浪费（用户等，而我们其实早就知道它
不可用）。

熔断的**状态机**在 ``gateway/model/resilience.py``（``BreakerStore`` 协议 +
``MemoryBreakerStore`` 实现 + ``BreakerPolicy`` 策略）。本模块只做一件事：把状态机
装到 provider 上，位置在 ``FallbackProvider`` 之内、``IdleTimeoutProvider`` 之外。

打开时直接抛 ``BreakerOpenError``，不发出真实调用；宿主的回退谓词把它认作
「换候选」，于是请求快速落到下一个候选。

## 状态必须跨 provider 重建共享

宿主通常每个请求都重建 provider（对话主循环每轮、每个候选各建一次）。store 若
跟着新建，「5 次失败 / 60s」窗口永远攒不满——熔断器装了等于没装。
``build_breaker_store`` 因此是**进程级单例**（按策略参数归档）：同策略的所有
provider 共享失败计数。

## 单副本限制

``MemoryBreakerStore`` 每个进程各熔一段，多副本时整体失效时间会变成 N ×
``open_seconds``。多副本部署需换成共享存储实现（同一组 ``acquire`` /
``on_success`` / ``on_failure`` / ``release`` 方法），替换点是
:func:`build_breaker_store`。
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Sequence
from typing import Any

from apexpilot.agentkit.model import BaseModelProvider, ModelCapabilities, ModelChunk
from apexpilot.gateway.model import (
    BreakerOpenError,
    BreakerPolicy,
    BreakerState,
    MemoryBreakerStore,
)
from apexpilot.gateway.model.resilience import breaker_key

__all__ = ("BreakerProvider", "build_breaker_store", "reset_breaker_stores")


#: 按策略参数归档的进程级熔断状态。
_STORES: dict[tuple[float, int, float, float], MemoryBreakerStore] = {}


def build_breaker_store(policy: BreakerPolicy) -> MemoryBreakerStore:
    """熔断状态存储：**进程级共享**，按策略参数归档。

    同策略参数的所有 provider 共用一个 store（模型之间按 ``breaker_key`` 区分）。
    换成 Redis 等多副本共享实现时，只需替换 ``MemoryBreakerStore`` 与这里。
    """
    key = (
        policy.failure_threshold,
        policy.window_seconds,
        policy.open_seconds,
        policy.half_open_max_calls,
    )
    store = _STORES.get(key)
    if store is None:
        store = MemoryBreakerStore(policy)
        _STORES[key] = store
    return store


def reset_breaker_stores() -> None:
    """清空进程级熔断状态。测试用：避免一个用例把模型熔断后污染后续用例。"""
    _STORES.clear()


class BreakerProvider(BaseModelProvider):
    """给单个候选套熔断。

    ``model_id`` / ``capabilities`` 原样透传被包装的 provider：熔断层不该改变
    「这是哪个模型、它能做什么」这两件对外可见的事。
    """

    __slots__ = ("_inner", "_key", "_policy", "_store")

    def __init__(
        self,
        inner: BaseModelProvider,
        *,
        store: MemoryBreakerStore,
        policy: BreakerPolicy,
    ) -> None:
        self._inner = inner
        self._store = store
        self._policy = policy
        #: 熔断键取 ``provider.model_id``：两条路由指向同一个供应商模型时，
        #: 分开统计只会让两边各自「攒够 5 次」才熔，等于把阈值放大一倍。
        self._key = breaker_key(inner)

    @property
    def model_id(self) -> str:
        return self._inner.model_id

    @property
    def capabilities(self) -> ModelCapabilities:
        return self._inner.capabilities

    async def _astream(
        self,
        messages: Sequence[Any],
        *,
        tools: Sequence[Any] = (),
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        state = await self._store.acquire(self._key, now=time.time())
        if state is BreakerState.OPEN:
            # ``retry_after`` 给调用方一个「等多久」的量，而不是只告诉它失败了。
            raise BreakerOpenError(self._key, retry_after=self._policy.open_seconds)

        try:
            async for chunk in self._inner.astream(messages, tools=tools, **options):
                yield chunk
        except GeneratorExit:
            # 调用方 aclose（用户断线、前端取消）：没有结论，归还半开探测位，
            # 既不算失败也不算成功——把它记成失败会让取消多的人先把熔断打开。
            await self._store.release(self._key, now=time.time())
            raise
        except Exception:
            await self._store.on_failure(self._key, now=time.time())
            raise
        else:
            await self._store.on_success(self._key, now=time.time())

    def __repr__(self) -> str:
        return f"BreakerProvider(model={self._key!r})"
