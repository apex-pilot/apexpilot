"""把流式响应原样交给宿主，并提供可选的累积器。

``ModelProvider.astream()`` 本身就是异步迭代器，宿主直接 ``async for`` 也能用。
这里多一层是因为**几乎每个宿主都要做同样三件事**：

1. 逐片推给前端（SSE / WebSocket）
2. 中途可能中断（用户点停止、工具调用需要先执行）
3. 流结束后拼成一条完整 ``Message`` 存进状态

第 1 件和第 3 件事互斥：``stream_once()`` 把整个流吃完才返回，做不到第 1 件；
而宿主要是自己边推边拼，第 3 件的拼接逻辑（正文 / 思考 / 工具调用分三处累积）
每处都要抄一遍，抄错的后果是下一轮请求缺字段被供应商 400。

所以分成两个东西：

- :func:`stream_chunks`：透明的转发，加一层「片类型检查」。
- :class:`ChunkAccumulator`：累积器，宿主想用就用，不用也不勉强。

宿主用法::

    acc = ChunkAccumulator()
    async for chunk in stream_chunks(provider, messages):
        await push_sse(chunk.delta_text)
        acc.add(chunk)
    message = acc.build()
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Optional

from .message import ContentBlock, Message
from .model import ModelChunk, ModelProvider, Usage

__all__ = ("ChunkAccumulator", "stream_chunks")


def stream_chunks(
    provider: ModelProvider,
    messages: Sequence[Message],
    *,
    tools: Sequence[Any] = (),
    options: Optional[dict[str, Any]] = None,
) -> AsyncIterator[ModelChunk]:
    """把 ``provider.astream()`` 交出去，一片不消费。

    参数与 ``stream_once`` 一致，区别只是**不消费**：拿到什么就给宿主什么。

    这里**直接返回** provider 的异步迭代器，而不是自己写 ``async for ... yield``：
    后者会多包一层生成器，宿主要在 ``__anext__()`` 挂起时中断（超时、用户点停止）
    就会撞上 ``RuntimeError: aclose(): asynchronous generator is already running``
    ——外层生成器无法在驱动内层的同时接收 close。直传则 ``aclose()`` 作用在
    provider 自己的生成器上，语义正确。

    超时由 provider 层负责（``IdleTimeoutProvider``），这里不重复计时。
    """
    return provider.astream(messages, tools=tools, **(options or {}))


@dataclass
class ChunkAccumulator:
    """把流式片段拼成一条 assistant ``Message``。

    三处独立的累积：

    - 正文：``delta_text`` 拼接成内容块
    - 思考：``delta_reasoning`` 拼接后放进 ``meta["reasoning_content"]``——
      下一轮要原样回传给供应商，不存就等于把已经拿到的思考内容扔了，
      思考模式下下一轮直接 400
    - 工具调用：``delta_tool_calls`` 里每项参数都已完整，直接追加即可
    """

    _texts: list[str] = field(default_factory=list, init=False)
    _reasonings: list[str] = field(default_factory=list, init=False)
    _calls: list[Any] = field(default_factory=list, init=False)
    _usage: Usage = field(default_factory=Usage, init=False)
    _finish_reason: Optional[str] = field(default=None, init=False)
    _count: int = field(default=0, init=False)

    def add(self, chunk: ModelChunk) -> None:
        """吃进一片。可以在循环里随时调用。"""
        self._count += 1
        if chunk.delta_text:
            self._texts.append(chunk.delta_text)
        if chunk.delta_reasoning:
            self._reasonings.append(chunk.delta_reasoning)
        if chunk.delta_tool_calls:
            self._calls.extend(chunk.delta_tool_calls)
        if chunk.usage is not None:
            self._usage = chunk.usage
        if chunk.finish_reason:
            self._finish_reason = chunk.finish_reason

    @property
    def text(self) -> str:
        """目前累积到的正文（流没结束时可以拿来做增量显示）。"""
        return "".join(self._texts)

    @property
    def reasoning(self) -> str:
        return "".join(self._reasonings)

    @property
    def chunk_count(self) -> int:
        """收到多少片。用于判断「流到底有没有开始」。"""
        return self._count

    @property
    def finish_reason(self) -> Optional[str]:
        return self._finish_reason

    @property
    def usage(self) -> Usage:
        return self._usage

    def build(self) -> Message:
        """拼成 assistant ``Message``。流没结束时调用会得到半截内容。"""
        text = self.text
        meta: dict[str, Any] = {}
        reasoning = self.reasoning
        if reasoning:
            meta["reasoning_content"] = reasoning
        blocks = (ContentBlock.text_block(text),) if text else ()
        return Message(
            role="assistant",
            content=blocks,
            tool_calls=tuple(self._calls),
            meta=meta,
        )
