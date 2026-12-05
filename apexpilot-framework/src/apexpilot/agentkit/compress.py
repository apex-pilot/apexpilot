"""上下文压缩：超窗口时把最早的一段对话压成一条摘要，而不是直接丢掉。

**为什么需要它**：`_trim` 的硬截断不报错，只表现为「模型突然不遵守一开始的约束」。
这类故障最难排查——对话看起来正常，只是早期说过的话被悄悄忘掉了。

四个判断点（见 ``docs/实施/P3-上下文压缩规格.md``）：

1. 摘要失败**降级到截断**，绝不阻塞对话。摘要要多调一次模型，而模型会超时、限流、
   返回空；为此新增一个失败点，比原来的截断更糟。
2. 只作用于发给模型的**副本**，不改调用方的 ``history``。摘要有损且不可逆，而同一份
   history 可能被多次使用（重试、换模型对比）。
3. 切分点必须落在**安全边界**（一条 user 消息处），不能拆散 ``assistant(tool_calls)``
   与其后的 ``tool`` 消息——拆了就是孤立 tool 结果，多数模型 API 直接拒绝。
4. 摘要消息用 ``assistant`` + 固定前缀。不用 system：很多中转只允许第一条是 system，
   中途插会被拒或被静默忽略，后者更糟（你以为压了，其实摘要被丢了）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from typing import Optional, Sequence

from .message import Message, Role
from .model import ModelProvider

__all__ = (
    "SUMMARY_PREFIX",
    "CompressionResult",
    "SummaryCache",
    "compress_history",
    "message_text",
)

#: 摘要消息的固定前缀。人和模型都该一眼看出这段不是原话。
SUMMARY_PREFIX = "【早期对话摘要】"

_SUMMARY_PROMPT = (
    "你是对话压缩器。把下面这段早期对话压成一段摘要，供后续对话继续使用。\n"
    "要求：\n"
    "1. 保留用户提出的约束、已做出的决定、已确认的事实、未完成的事；\n"
    "2. 丢弃寒暄、重复确认、已被推翻的方案；\n"
    "3. 不超过 200 字，用第三人称陈述（如「用户要求…」「已确定…」）；\n"
    "4. 只输出摘要正文，不要标题、不要解释。"
)


@dataclass(frozen=True)
class CompressionResult:
    """压缩结果。**永远可用**——失败时 ``messages`` 是截断后的历史，不是异常。"""

    messages: tuple[Message, ...]
    #: 被压成摘要的消息条数（降级时为 0）
    summarized: int = 0
    #: 这次是否真的调了模型（命中缓存时为 False）
    used_model: bool = False
    cached: bool = False
    #: 给日志与面板看的一句话：为什么没压 / 为什么降级
    note: str = ""


class SummaryCache:
    """按「被压掉那段的指纹」缓存摘要。

    为什么必须有：长对话会**每轮**都超过阈值，不缓存就是每轮一次摘要调用，而那正是
    最贵的时候。前缀一旦变化（新消息进了压缩区），旧指纹自然不再命中，所以只需要
    很小的容量。
    """

    __slots__ = ("_capacity", "_items")

    def __init__(self, capacity: int = 8) -> None:
        if capacity < 1:
            raise ValueError(f"capacity 至少为 1，当前 {capacity}")
        self._capacity = capacity
        self._items: dict[str, str] = {}

    def get(self, key: str) -> Optional[str]:
        return self._items.get(key)

    def put(self, key: str, value: str) -> None:
        # dict 保持插入顺序，超容量就丢最早那条（近似 LRU，够用且没有链表开销）
        if key not in self._items and len(self._items) >= self._capacity:
            self._items.pop(next(iter(self._items)), None)
        self._items[key] = value

    def __len__(self) -> int:
        return len(self._items)


# ------------------------------------------------------------------ 内部工具


def message_text(message: Message) -> str:
    """把一条消息摊平成文本。工具调用写成 ``[调用 name(args)]``，便于模型理解发生了什么。

    公开而不是私有：检索式注入（``recall``）要用同一份摊平规则。两处各写一份的话，
    「压缩时看到的文本」与「检索时匹配的文本」会逐渐分叉，表现成「明明说过却检不到」。
    """
    parts = [block.text for block in message.content if block.text]
    body = " ".join(part.strip() for part in parts if part.strip())
    if message.tool_calls:
        calls = "；".join(
            f"[调用 {call.name}({json.dumps(dict(call.arguments), ensure_ascii=False)})]"
            for call in message.tool_calls
        )
        body = f"{body} {calls}".strip()
    return body


def _transcript(messages: Sequence[Message]) -> str:
    lines = [f"{message.role.value}: {message_text(message)}" for message in messages]
    return "\n".join(line for line in lines if line.strip())


def _fingerprint(messages: Sequence[Message]) -> str:
    """被压掉那段的稳定指纹。用内容而不是条数：同样 10 条，内容不同就是不同摘要。"""
    digest = hashlib.sha256()
    for message in messages:
        digest.update(message.role.value.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(message_text(message).encode("utf-8"))
        digest.update(b"\x01")
    return digest.hexdigest()


def _split_index(messages: Sequence[Message], keep_recent: int) -> Optional[int]:
    """选切分点：返回 i 表示 ``messages[:i]`` 被压缩、``messages[i:]`` 保留原文。

    从「倒数第 ``keep_recent`` 条」往前找最近的一条 user 消息。用户消息天然是一轮
    对话的起点，切在这里不会拆散 ``assistant(tool_calls)`` 与随后的 ``tool``。

    :return: ``None`` 表示找不到安全边界（整段都没有 user 消息），此时不压缩。
    """
    start = max(1, len(messages) - keep_recent)
    for index in range(start, 0, -1):
        if messages[index].role is Role.USER:
            return index
    return None


async def _ask_model(model: ModelProvider, transcript: str) -> str:
    chunks: list[str] = []
    prompt = f"{_SUMMARY_PROMPT}\n\n--- 早期对话 ---\n{transcript}"
    async for chunk in model.astream([Message.user(prompt)], tools=()):
        if chunk.delta_text:
            chunks.append(chunk.delta_text)
    return "".join(chunks)


def _summary_message(summary: str) -> Message:
    return Message.assistant(f"{SUMMARY_PREFIX}\n{summary}")


# ------------------------------------------------------------------ 对外入口


async def compress_history(
    history: Sequence[Message],
    *,
    model: ModelProvider,
    threshold: int,
    keep_recent: int,
    timeout: float,
    cache: Optional[SummaryCache] = None,
) -> CompressionResult:
    """把超窗口的最早一段压成摘要。**不抛异常**，失败一律降级为截断。

    :param history: 调用方的历史。本函数**不改它**（判断点 2）。
    :param threshold: 超过这么多条才压。
    :param keep_recent: 最近这么多条保留原文。
    :param timeout: 单次摘要调用的上限（秒）。
    :param cache: 可选的摘要缓存；长对话里不缓存就是每轮一次模型调用。
    """
    messages = tuple(history)
    if len(messages) <= threshold:
        return CompressionResult(messages=messages, note="未超过阈值")

    split = _split_index(messages, keep_recent)
    if split is None:
        return CompressionResult(
            messages=messages,
            note="找不到安全切分点（整段没有 user 消息），不压缩",
        )

    head = messages[:split]
    tail = messages[split:]
    key = _fingerprint(head)

    if cache is not None:
        hit = cache.get(key)
        if hit is not None:
            return CompressionResult(
                messages=(_summary_message(hit), *tail),
                summarized=len(head),
                cached=True,
                note="命中缓存，没有重复调用模型",
            )

    try:
        raw = await asyncio.wait_for(_ask_model(model, _transcript(head)), timeout=timeout)
    except (TimeoutError, asyncio.TimeoutError):
        return CompressionResult(
            messages=tuple(tail),
            note=f"摘要超时（{timeout}s），已降级为截断",
        )
    except Exception as exc:  # noqa: BLE001 - 任何失败都不能阻塞对话
        return CompressionResult(
            messages=tuple(tail),
            note=f"摘要失败，已降级为截断：{type(exc).__name__}: {exc}",
        )

    summary = raw.strip()
    if not summary:
        # 空摘要比没有摘要更糟：它会让模型以为「早期什么都没发生」
        return CompressionResult(
            messages=tuple(tail),
            note="摘要为空，已降级为截断",
        )

    if cache is not None:
        cache.put(key, summary)

    return CompressionResult(
        messages=(_summary_message(summary), *tail),
        summarized=len(head),
        used_model=True,
    )
