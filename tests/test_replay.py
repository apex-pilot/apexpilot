"""``agentkit/replay`` 的验证：模型响应 tape（执行重放的第一层）。

断言按规格 §2 的八个判断点组织，每条都对应一个具体的错误形态——不是「跑通即通过」。
最要紧的三条：miss 不许静默联网、半截流不许写盘、key 不许把内存地址算进去。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from apexpilot.agentkit import (
    FileTapeStore,
    MemoryTapeStore,
    TapeMissError,
    TapeMode,
    TapeProvider,
    tape_key,
)
from apexpilot.agentkit.message import Message, ToolCall
from apexpilot.agentkit.model import (
    BaseModelProvider,
    ModelCapabilities,
    ModelChunk,
    Usage,
)
from apexpilot.agentkit.tool import ToolSpec

SCHEMA = {"type": "object", "properties": {"text": {"type": "string"}}}


# ------------------------------------------------------------------ 测试用 provider
class _MockProvider(BaseModelProvider):
    """可数的假 provider：它的 ``calls`` 就是「有没有真的打过模型」的证据。"""

    def __init__(
        self,
        chunks: Sequence[ModelChunk],
        *,
        model_id: str = "mock/model",
        supports_tools: bool = True,
    ) -> None:
        self._chunks = list(chunks)
        self._model_id = model_id
        self._caps = ModelCapabilities(supports_tools=supports_tools)
        self.calls: list[dict[str, Any]] = []

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def capabilities(self) -> ModelCapabilities:
        return self._caps

    async def _astream(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[Any] = (),
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        self.calls.append({"messages": list(messages), "options": options})
        for chunk in self._chunks:
            yield chunk


def _chunks() -> list[ModelChunk]:
    return [
        ModelChunk(delta_text="你好"),
        ModelChunk(delta_text="，"),
        ModelChunk(
            delta_tool_calls=(ToolCall(id="c1", name="module:demo.echo", arguments={"t": "x"}),),
            usage=Usage(input_tokens=3, output_tokens=2),
            finish_reason="stop",
        ),
    ]


def _msg(text: str = "hi") -> list[Message]:
    return [Message.user(text)]


# ================================================================== 判断点 2：录制与回放
async def test_record_then_replay_is_byte_identical() -> None:
    store = MemoryTapeStore()
    real = _MockProvider(_chunks())
    recorder = TapeProvider(real, store, mode=TapeMode.RECORD)

    recorded = [chunk async for chunk in recorder.astream(_msg())]
    assert len(recorded) == 3
    assert recorder.recorded == 1 and len(store) == 1

    # 回放不需要真实 provider：CI 里不该有 API key
    player = TapeProvider(None, store, mode=TapeMode.REPLAY, model_id="mock/model")
    replayed = [chunk async for chunk in player.astream(_msg())]

    assert replayed == recorded
    assert player.hits == 1 and player.misses == 0


async def test_replay_does_not_touch_the_real_provider() -> None:
    """判断点 2：命中时绝不能调用 wrapped。"""
    store = MemoryTapeStore()
    real = _MockProvider(_chunks())
    await _drain(TapeProvider(real, store, mode=TapeMode.RECORD))
    calls_after_record = len(real.calls)

    player = TapeProvider(real, store, mode=TapeMode.REPLAY)
    await _drain(player)
    assert len(real.calls) == calls_after_record, "回放却打了真实模型"
    assert player.hits == 1


async def _drain(provider: BaseModelProvider) -> None:
    async for _ in provider.astream(_msg()):
        pass


async def test_replay_miss_raises_instead_of_falling_back() -> None:
    """判断点 2：miss 直接报错。静默联网会让「确定性测试」变成偶尔联网却仍然绿。"""
    store = MemoryTapeStore()
    real = _MockProvider(_chunks())
    await _drain(TapeProvider(real, store, mode=TapeMode.RECORD))

    player = TapeProvider(real, store, mode=TapeMode.REPLAY)
    with pytest.raises(TapeMissError) as caught:
        await _drain_with(player, _msg("换了一个问题"))

    message = str(caught.value)
    assert "tape 未命中" in message
    assert "TapeMode.RECORD" in message, "报错要给出修法，不能只说没命中"
    assert "换了一个问题" in message, "报错要能看出是哪条请求"
    assert player.misses == 1
    assert len(real.calls) == 1, "miss 之后绝不能悄悄打真实模型"


async def _drain_with(provider: BaseModelProvider, messages: list[Message]) -> None:
    async for _ in provider.astream(messages):
        pass


# ================================================================== 判断点 1：key 的构成
def test_same_request_gives_same_key() -> None:
    assert tape_key("m", _msg()) == tape_key("m", _msg())


def test_key_changes_when_messages_change() -> None:
    assert tape_key("m", _msg("a")) != tape_key("m", _msg("b"))


def test_key_changes_when_model_changes() -> None:
    assert tape_key("m1", _msg()) != tape_key("m2", _msg())


def test_key_changes_when_options_change() -> None:
    assert tape_key("m", _msg(), options={"temperature": 0}) != tape_key(
        "m", _msg(), options={"temperature": 0.7}
    )


def test_key_includes_tool_schema() -> None:
    """判断点 5：只算工具名会命中一条「旧工具集下录的响应」。"""
    loose = ToolSpec(id="module:demo.echo", fn=lambda **_: None, parameters=SCHEMA)
    tight = ToolSpec(
        id="module:demo.echo",
        fn=lambda **_: None,
        parameters={"type": "object", "properties": {"text": {"type": "number"}}},
    )
    assert tape_key("m", _msg(), tools=[loose]) != tape_key("m", _msg(), tools=[tight])


def test_key_ignores_tool_implementation() -> None:
    """工具的**实现**不进 key：改实现不该让整份 tape 失效。"""
    a = ToolSpec(id="module:demo.echo", fn=lambda **_: "a", parameters=SCHEMA)
    b = ToolSpec(id="module:demo.echo", fn=lambda **_: "b", parameters=SCHEMA)
    assert tape_key("m", _msg(), tools=[a]) == tape_key("m", _msg(), tools=[b])


def test_key_is_stable_for_unserializable_options() -> None:
    """未知对象只取类型名：用 repr 会把内存地址算进哈希，第二次就永远 miss。"""

    class _Opaque:
        pass

    first = tape_key("m", _msg(), options={"cb": _Opaque()})
    second = tape_key("m", _msg(), options={"cb": _Opaque()})
    assert first == second


# ================================================================== 判断点 3：半截流不写盘
async def test_abandoned_stream_is_not_recorded() -> None:
    store = MemoryTapeStore()
    provider = TapeProvider(_MockProvider(_chunks()), store, mode=TapeMode.RECORD)

    stream = provider.astream(_msg())
    await stream.__anext__()  # 只取第一片就放弃
    await stream.aclose()

    assert provider.partial == 1
    assert provider.recorded == 0
    assert len(store) == 0, "半截 tape 比没有 tape 更难查"


async def test_completed_stream_is_recorded_exactly_once() -> None:
    store = MemoryTapeStore()
    provider = TapeProvider(_MockProvider(_chunks()), store, mode=TapeMode.RECORD)
    await _drain(provider)
    assert provider.recorded == 1
    assert provider.partial == 0
    assert len(store) == 1


# ================================================================== 判断点 8：三态
async def test_auto_mode_records_on_miss_then_replays() -> None:
    store = MemoryTapeStore()
    real = _MockProvider(_chunks())
    player = TapeProvider(real, store, mode=TapeMode.AUTO)

    first = [chunk async for chunk in player.astream(_msg())]
    assert len(real.calls) == 1 and player.misses == 1 and player.recorded == 1

    second = [chunk async for chunk in player.astream(_msg())]
    assert len(real.calls) == 1, "第二次不该再打真实模型"
    assert second == first
    assert player.hits == 1


async def test_record_mode_overwrites_existing_tape() -> None:
    store = MemoryTapeStore()
    await _drain(
        TapeProvider(_MockProvider([ModelChunk(delta_text="旧")]), store, mode=TapeMode.RECORD)
    )

    await _drain(
        TapeProvider(_MockProvider([ModelChunk(delta_text="新")]), store, mode=TapeMode.RECORD)
    )

    player = TapeProvider(None, store, mode=TapeMode.REPLAY, model_id="mock/model")
    chunks = [chunk async for chunk in player.astream(_msg())]
    assert [chunk.delta_text for chunk in chunks] == ["新"]


# ================================================================== 装配期校验
def test_record_and_auto_require_a_real_provider() -> None:
    with pytest.raises(TypeError, match="真实 provider"):
        TapeProvider(None, MemoryTapeStore(), mode=TapeMode.RECORD)
    with pytest.raises(TypeError, match="真实 provider"):
        TapeProvider(None, MemoryTapeStore(), mode=TapeMode.AUTO)


def test_empty_model_id_is_rejected() -> None:
    with pytest.raises(TypeError, match="model_id"):
        TapeProvider(_MockProvider(_chunks(), model_id=""), MemoryTapeStore(), mode=TapeMode.RECORD)


async def test_replay_rejects_tape_without_that_model() -> None:
    """拿错文件 / 写错 model_id 必须在**装配期**报，而不是第一次请求才 miss。"""
    store = MemoryTapeStore()
    await _drain(
        TapeProvider(_MockProvider(_chunks(), model_id="real/model"), store, mode=TapeMode.RECORD)
    )

    with pytest.raises(ValueError, match="没有任何 model_id"):
        TapeProvider(None, store, mode=TapeMode.REPLAY, model_id="typo/model")


async def test_replay_capabilities_are_open_enough_to_play_tools() -> None:
    """回放时若沿用默认 supports_tools=False，带工具的请求会在基类就被拦掉。"""
    store = MemoryTapeStore()
    tool = ToolSpec(id="module:demo.echo", fn=lambda **_: None, parameters=SCHEMA)
    await _drain_with_tool(
        TapeProvider(_MockProvider(_chunks()), store, mode=TapeMode.RECORD), tool
    )

    player = TapeProvider(None, store, mode=TapeMode.REPLAY, model_id="mock/model")
    assert player.capabilities.supports_tools is True
    chunks = [chunk async for chunk in player.astream(_msg(), tools=[tool])]
    assert len(chunks) == 3


async def _drain_with_tool(provider: BaseModelProvider, tool: Any) -> None:
    async for _ in provider.astream(_msg(), tools=[tool]):
        pass


# ================================================================== 文件存储
async def test_file_store_round_trips_through_disk(tmp_path: Path) -> None:
    path = tmp_path / "tapes.json"
    real = _MockProvider(_chunks())

    recorder = TapeProvider(real, FileTapeStore(path), mode=TapeMode.RECORD)
    recorded = [chunk async for chunk in recorder.astream(_msg())]
    assert path.exists()

    # 换一个新实例，模拟「另一个进程读同一个 tape」
    player = TapeProvider(None, FileTapeStore(path), mode=TapeMode.REPLAY, model_id="mock/model")
    replayed = [chunk async for chunk in player.astream(_msg())]
    assert replayed == recorded


async def test_file_store_sorts_keys_for_readable_diffs(tmp_path: Path) -> None:
    """判断点 6：tape 要进版本库，diff 必须可读——所以文件里 key 有序。"""
    path = tmp_path / "tapes.json"
    store = FileTapeStore(path)
    for text in ("c", "a", "b"):
        await _drain_with(
            TapeProvider(_MockProvider([ModelChunk(delta_text=text)]), store, mode=TapeMode.RECORD),
            _msg(text),
        )

    raw = json.loads(path.read_text(encoding="utf-8"))
    keys = list(raw["tapes"])
    assert keys == sorted(keys)
    assert raw["schema_version"] == 1


def test_file_store_rejects_unknown_schema(tmp_path: Path) -> None:
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"schema_version": 99, "tapes": {}}), encoding="utf-8")
    with pytest.raises(ValueError, match="schema_version"):
        FileTapeStore(path).keys()


def test_file_store_starts_empty_when_missing(tmp_path: Path) -> None:
    store = FileTapeStore(tmp_path / "nope.json")
    assert len(store) == 0
    assert store.keys() == ()
