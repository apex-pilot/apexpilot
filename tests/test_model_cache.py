"""模型响应缓存（Q-21）的契约。

守五件事：

* **默认关闭**，关了就完全不介入（不改变既有行为，裁决原则 2）；
* 命中**不再触网**（用 provider 调用次数断言，而不是靠返回值猜）；
* **永不缓存**带工具 / 高温 / 多模态的请求——错命中比不命中糟得多；
* 流式命中按块**回放**，并且每块标 ``cache_hit=True``；
* TTL 到点必 miss（时钟可注入，不靠 sleep）。
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Sequence

from apexpilot.agentkit.cache import (
    CachePolicy,
    CachingProvider,
    MemoryCacheStore,
    cache_key,
)
from apexpilot.agentkit.message import BlockKind, ContentBlock, Message, ToolCall
from apexpilot.agentkit.model import BaseModelProvider, ModelCapabilities, ModelChunk


class _Counting(BaseModelProvider):
    """每次调用计数——缓存命中必须表现为「没调用」。"""

    def __init__(
        self,
        chunks: Sequence[ModelChunk] | None = None,
        *,
        supports_tools: bool = False,
        supports_vision: bool = False,
    ) -> None:
        self.calls = 0
        self._chunks = tuple(chunks or (ModelChunk(delta_text="你好", finish_reason="stop"),))
        self._caps = ModelCapabilities(
            supports_tools=supports_tools, supports_vision=supports_vision
        )

    @property
    def model_id(self) -> str:
        return "stub-model"

    @property
    def capabilities(self) -> ModelCapabilities:
        return self._caps

    async def _astream(
        self,
        messages: tuple[Message, ...],
        *,
        tools: tuple[Any, ...],
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        self.calls += 1
        for chunk in self._chunks:
            yield chunk


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


def _messages(text: str = "你好") -> list[Message]:
    return [Message.user(text)]


async def test_disabled_policy_changes_nothing() -> None:
    provider = _Counting()
    cached = CachingProvider(provider)  # 默认 CachePolicy() → enabled=False

    first = await cached.ainvoke(_messages())
    second = await cached.ainvoke(_messages())

    assert provider.calls == 2  # 完全透传
    assert first.message.text == second.message.text
    assert cached.stats.hits == 0
    assert cached.stats.skip_reasons["disabled"] == 2


async def test_enabled_policy_hits_without_touching_provider() -> None:
    provider = _Counting()
    cached = CachingProvider(provider, policy=CachePolicy(enabled=True))

    first = await cached.ainvoke(_messages())
    second = await cached.ainvoke(_messages())

    assert provider.calls == 1  # 第二次没触网
    assert first.message.text == second.message.text
    assert cached.stats.hits == 1
    assert cached.stats.misses == 1
    assert cached.stats.writes == 1


async def test_high_temperature_is_never_cached() -> None:
    provider = _Counting()
    cached = CachingProvider(provider, policy=CachePolicy(enabled=True))

    await cached.ainvoke(_messages(), temperature=0.9)
    await cached.ainvoke(_messages(), temperature=0.9)

    assert provider.calls == 2
    assert cached.stats.skip_reasons["temperature"] == 2


async def test_tool_calls_are_never_cached_by_default() -> None:
    provider = _Counting(supports_tools=True)
    cached = CachingProvider(provider, policy=CachePolicy(enabled=True))
    tools = [{"name": "builtin.echo"}]

    await cached.ainvoke(_messages(), tools=tools)
    await cached.ainvoke(_messages(), tools=tools)

    assert provider.calls == 2
    assert cached.stats.skip_reasons["tools"] == 2


async def test_multimodal_input_is_skipped() -> None:
    provider = _Counting(supports_vision=True)
    cached = CachingProvider(provider, policy=CachePolicy(enabled=True))
    image = ContentBlock(kind=BlockKind.IMAGE, url="https://x/a.png", mime="image/png")

    await cached.ainvoke([Message.user("看图", image)])

    assert provider.calls == 1
    assert cached.stats.skip_reasons["multimodal:image"] == 1


async def test_streaming_replays_cached_chunks_with_flag() -> None:
    provider = _Counting(
        chunks=(ModelChunk(delta_text="你"), ModelChunk(delta_text="好", finish_reason="stop"))
    )
    cached = CachingProvider(provider, policy=CachePolicy(enabled=True))
    messages = _messages()

    first = [chunk async for chunk in cached.astream(messages)]
    second = [chunk async for chunk in cached.astream(messages)]

    assert provider.calls == 1
    assert [chunk.cache_hit for chunk in first] == [False, False]
    assert [chunk.cache_hit for chunk in second] == [True, True]
    # 回放的块边界必须与首次一致，否则前端会看到文本被重新切段
    assert [chunk.delta_text for chunk in first] == [chunk.delta_text for chunk in second]


async def test_ttl_expiry_forces_a_miss() -> None:
    clock = _Clock()
    provider = _Counting()
    store = MemoryCacheStore(clock=clock)
    cached = CachingProvider(
        provider, store=store, policy=CachePolicy(enabled=True, ttl=10.0), clock=clock
    )

    await cached.ainvoke(_messages())
    await cached.ainvoke(_messages())
    clock.now += 11.0  # 过期
    await cached.ainvoke(_messages())

    assert provider.calls == 2
    assert cached.stats.hits == 1


def test_cache_key_changes_with_sampling_params() -> None:
    base = cache_key("m1", _messages(), temperature=0.0)
    assert base == cache_key("m1", _messages(), temperature=0.0)
    assert base != cache_key("m1", _messages(), temperature=0.5)
    assert base != cache_key("m2", _messages(), temperature=0.0)
    assert base != cache_key("m1", _messages("换个说法"), temperature=0.0)


def test_cache_key_is_stable_under_tool_call_ordering() -> None:
    """工具 schema 顺序不同但内容相同，不应造成两倍缓存条目。"""
    call_a = ToolCall(id="1", name="builtin.echo", arguments={"b": 2, "a": 1})
    call_b = ToolCall(id="1", name="builtin.echo", arguments={"a": 1, "b": 2})
    key_a = cache_key("m1", _messages(), tools=[call_a])
    key_b = cache_key("m1", _messages(), tools=[call_b])
    assert key_a == key_b


async def test_store_evicts_when_full() -> None:
    clock = _Clock()
    store = MemoryCacheStore(max_entries=2, clock=clock)
    cached = CachingProvider(
        _Counting(), store=store, policy=CachePolicy(enabled=True, max_entries=2), clock=clock
    )
    for text in ("a", "b", "c", "a"):
        await cached.ainvoke(_messages(text))

    assert len(store) == 2  # 不会无界增长
