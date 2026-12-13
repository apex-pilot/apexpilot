"""熔断组合器。

最要紧的一条：宿主每个请求都重建 provider，store 若跟着新建
「5 次失败 / 60s」窗口永远攒不满——熔断器装了等于没装。所以 store 必须是进程级
共享，且换来的 provider 要能直接被拒。
"""

from __future__ import annotations

import pytest

from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import BaseModelProvider, ModelCapabilities
from apexpilot.gateway.model import BreakerOpenError, BreakerPolicy
from apexpilot.providers.breaker import (
    BreakerProvider,
    build_breaker_store,
    reset_breaker_stores,
)


class _AlwaysFail(BaseModelProvider):
    """固定失败的 provider：用来给熔断器喂失败次数。"""

    @property
    def model_id(self) -> str:
        return "test:always-fail"

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities(supports_tools=False)

    async def _astream(self, messages, *, tools=(), **options):
        raise RuntimeError("boom")
        yield  # pragma: no cover - 使函数成为 async generator


async def _first_error(provider) -> Exception | None:
    try:
        async for _ in provider.astream([Message.user("hi")]):
            pass
    except Exception as exc:  # noqa: BLE001 - 断言用，原样返回
        return exc
    return None


def test_same_policy_shares_one_store():
    reset_breaker_stores()
    policy = BreakerPolicy()
    assert build_breaker_store(policy) is build_breaker_store(BreakerPolicy())


def test_different_policy_gets_separate_store():
    reset_breaker_stores()
    assert build_breaker_store(BreakerPolicy()) is not build_breaker_store(
        BreakerPolicy(failure_threshold=2)
    )


def test_reset_clears_state():
    reset_breaker_stores()
    first = build_breaker_store(BreakerPolicy())
    reset_breaker_stores()
    assert build_breaker_store(BreakerPolicy()) is not first


@pytest.mark.asyncio
async def test_breaker_opens_across_provider_rebuilds():
    """两个 BreakerProvider 共享 store：前者的失败会让后者直接被拒。"""
    reset_breaker_stores()
    policy = BreakerPolicy(failure_threshold=2, open_seconds=60)
    store = build_breaker_store(policy)

    for _ in range(2):
        provider = BreakerProvider(_AlwaysFail(), store=store, policy=policy)
        assert isinstance(await _first_error(provider), RuntimeError)

    rebuilt = BreakerProvider(_AlwaysFail(), store=store, policy=policy)
    assert isinstance(await _first_error(rebuilt), BreakerOpenError)


def test_breaker_passes_through_model_identity_and_capabilities():
    """熔断层不该改变「这是哪个模型、它能做什么」这两件对外可见的事。"""
    reset_breaker_stores()
    policy = BreakerPolicy()
    provider = BreakerProvider(_AlwaysFail(), store=build_breaker_store(policy), policy=policy)
    assert provider.model_id == "test:always-fail"
    assert provider.capabilities.supports_tools is False
