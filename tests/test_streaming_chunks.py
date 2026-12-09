"""``stream_chunks`` 转发与 ``ChunkAccumulator`` 拼接。"""

from __future__ import annotations

import asyncio

from apexpilot.agentkit.message import ContentBlock, Message, Role, ToolCall
from apexpilot.agentkit.model import ModelChunk
from apexpilot.agentkit.streaming import ChunkAccumulator, stream_chunks


class _StubProvider:
    def __init__(self, chunks):
        self._chunks = chunks
        self.seen_options = None
        self.seen_tools = None

    async def astream(self, messages, *, tools=(), **options):
        self.seen_tools = tools
        self.seen_options = options
        for chunk in self._chunks:
            yield chunk


def _run(coro):
    return asyncio.run(coro)


def test_forwards_every_chunk_in_order():
    chunks = [ModelChunk(delta_text="a"), ModelChunk(delta_text="b"), ModelChunk(delta_text="c")]
    provider = _StubProvider(chunks)
    got = []

    async def collect():
        async for chunk in stream_chunks(provider, []):
            got.append(chunk.delta_text)

    _run(collect())
    assert got == ["a", "b", "c"]


def test_passes_tools_and_options_through():
    provider = _StubProvider([ModelChunk(delta_text="x")])

    async def go():
        async for _ in stream_chunks(provider, [], tools=["t1"], options={"temperature": 0.3}):
            pass

    _run(go())
    assert provider.seen_tools == ["t1"]
    assert provider.seen_options == {"temperature": 0.3}


def test_host_can_break_midway():
    """中途 break 后不应该继续消费——否则用户点「停止」要等整轮跑完。"""
    consumed = []

    class _Counter:
        async def astream(self, messages, *, tools=(), **options):
            for i in range(10):
                consumed.append(i)
                yield ModelChunk(delta_text=str(i))

    async def go():
        async for chunk in stream_chunks(_Counter(), []):
            if chunk.delta_text == "2":
                break

    _run(go())
    assert consumed == [0, 1, 2], "break 之后不应再产出"


def test_accumulator_joins_text():
    acc = ChunkAccumulator()
    for piece in ["你", "好", "世界"]:
        acc.add(ModelChunk(delta_text=piece))
    assert acc.text == "你好世界"
    msg = acc.build()
    assert msg.role == Role.ASSISTANT
    assert msg.content == (ContentBlock.text_block("你好世界"),)


def test_accumulator_keeps_reasoning_separate_from_text():
    """思考内容不能混进正文，但必须留在 meta 里回传。"""
    acc = ChunkAccumulator()
    acc.add(ModelChunk(delta_reasoning="先想一"))
    acc.add(ModelChunk(delta_reasoning="想"))
    acc.add(ModelChunk(delta_text="答案"))
    msg = acc.build()
    assert acc.text == "答案"
    assert msg.meta["reasoning_content"] == "先想一想"
    assert "先想" not in acc.text


def test_accumulator_collects_tool_calls():
    acc = ChunkAccumulator()
    acc.add(ModelChunk(delta_tool_calls=(
            ToolCall(id="c1", name="read_file", arguments={"p": "/a"}),
        )))
    acc.add(ModelChunk(delta_tool_calls=(
            ToolCall(id="c2", name="read_file", arguments={"p": "/b"}),
        )))
    msg = acc.build()
    assert [c.id for c in msg.tool_calls] == ["c1", "c2"]


def test_accumulator_text_only_message_has_empty_content_when_no_text():
    """纯工具调用的一轮没有正文，content 应为空元组而不是 ``("",)``。"""
    acc = ChunkAccumulator()
    acc.add(ModelChunk(delta_tool_calls=(ToolCall(id="c1", name="ls", arguments={}),)))
    msg = acc.build()
    assert msg.content == ()


def test_accumulator_tracks_finish_reason_and_chunk_count():
    acc = ChunkAccumulator()
    assert acc.chunk_count == 0
    acc.add(ModelChunk(delta_text="x"))
    acc.add(ModelChunk(delta_text="", finish_reason="stop"))
    assert acc.chunk_count == 2
    assert acc.finish_reason == "stop"


def test_end_to_end_stream_to_message():
    """完整走一遍：转发 → 累积 → 拼消息。"""
    chunks = [
        ModelChunk(delta_reasoning="思考"),
        ModelChunk(delta_text="你好"),
        ModelChunk(delta_text="！"),
        ModelChunk(delta_text="", finish_reason="stop"),
    ]
    acc = ChunkAccumulator()

    async def go():
        user_msg = Message(role=Role.USER, content=(ContentBlock.text_block("hi"),))
        async for chunk in stream_chunks(_StubProvider(chunks), [user_msg]):
            acc.add(chunk)
        return acc.build()

    msg = _run(go())
    assert "".join(b.text or "" for b in msg.content) == "你好！"
    assert msg.meta["reasoning_content"] == "思考"
    assert acc.finish_reason == "stop"


def test_can_aclose_while_suspended():
    """在 __anext__ 挂起状态下中断（超时 / 用户点停止）不能报 already running。

    如果 stream_chunks 自己写 ``async for ... yield``，它就是个包了一层的生成器，
    aclose() 会试图在驱动内层的同时关闭它 —— 直接炸。直传 provider 的迭代器才安全。
    """
    class _Slow:
        async def astream(self, messages, *, tools=(), **options):
            yield ModelChunk(delta_text="a")
            yield ModelChunk(delta_text="b")

    async def go():
        it = stream_chunks(_Slow(), [])
        first = await it.__anext__()
        assert first.delta_text == "a"
        # 模拟「消费方拿到一片后决定不要了」
        await it.aclose()

    _run(go())
