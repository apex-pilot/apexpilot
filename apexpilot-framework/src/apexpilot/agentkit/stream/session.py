"""订阅会话：把「某条 offset 之后的事件」一条条交出来，并在追平后等待。

这里有三处容易写错，都在代码里标出来了：

1. ``last_event_id`` 的解析要严格——传错了应当立刻报错，而不是静默从头开始推，
   否则客户端会收到重复内容却毫无察觉；
2. 「执行已结束」不等于「事件已读完」，两者之间有竞态窗口，必须再读一次；
3. 追平后要阻塞等待，不能读完就返回，否则调用方会误以为执行已经结束。
"""

from __future__ import annotations

import asyncio
import threading
from typing import TYPE_CHECKING, AsyncIterator, Iterator

from .errors import InvalidLastEventIdError
from .events import StreamEvent, to_stream_event

if TYPE_CHECKING:  # pragma: no cover - 仅类型标注，避免运行期循环 import
    from .handle import ExecutionHandle

__all__ = ("StreamSession", "astream")

_SENTINEL = object()


def parse_last_event_id(raw: str | int | None) -> int:
    """把 Last-Event-ID 解析成 offset。

    ``None`` 表示从头开始（offset ``-1``，语义是「第 -1 条之后」，即第一条）。
    接受 ``int`` 是为了让服务端内部调用不必来回转字符串。
    """
    if raw is None:
        return -1
    if isinstance(raw, int) and not isinstance(raw, bool):
        if raw < -1:
            raise InvalidLastEventIdError(raw)
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if text:
            digits = text[1:] if text.startswith("-") else text
            if digits.isdigit():
                value = int(text)
                if value >= -1:
                    return value
    raise InvalidLastEventIdError(raw)


class StreamSession:
    """一次订阅。多个会话互不影响，各自维护自己的游标。"""

    def __init__(
        self,
        handle: ExecutionHandle,
        last_event_id: str | int | None = None,
        *,
        batch_size: int = 64,
        poll_timeout: float = 0.05,
    ) -> None:
        if batch_size < 1:
            raise ValueError(f"batch_size 必须 >= 1，当前为 {batch_size!r}")
        self._handle = handle
        self._cursor = parse_last_event_id(last_event_id)
        self._batch_size = batch_size
        self._poll_timeout = poll_timeout

    @property
    def cursor(self) -> int:
        """已经交出去的最后一个 offset。断线时把 ``str(cursor)`` 当作 Last-Event-ID。"""
        return self._cursor

    @property
    def last_event_id(self) -> str | None:
        return None if self._cursor < 0 else str(self._cursor)

    def __iter__(self) -> Iterator[StreamEvent]:
        while True:
            batch = self._handle.read_since(self._cursor, self._batch_size)
            if batch:
                for offset, event in batch:
                    self._cursor = offset
                    yield to_stream_event(offset, event)
                continue

            if self._handle.done:
                # 执行已结束，但上面那次读可能发生在最后一批事件落库之前——
                # 两者之间存在窗口。再读一次确认真的没有了，才能结束。
                tail = self._handle.read_since(self._cursor, self._batch_size)
                if not tail:
                    return
                for offset, event in tail:
                    self._cursor = offset
                    yield to_stream_event(offset, event)
                continue

            # 追平了：阻塞等新事件。超时轮转一次，用于复查执行是否已结束
            # （执行体结束时也会 wake，这里是双保险）。
            self._handle.wait_for_events(self._cursor, self._poll_timeout)


async def astream(
    handle: ExecutionHandle,
    last_event_id: str | int | None = None,
) -> AsyncIterator[StreamEvent]:
    """``StreamSession`` 的 asyncio 包装。

    不是真异步：执行器本身是同步的（内部用线程池跑并发分支）。这里把同步迭代
    放到工作线程，用队列桥到事件循环——目的是让 asyncio 使用者不必自己写
    ``run_in_executor``，而不是假装底层变成了异步。
    """
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[StreamEvent | object] = asyncio.Queue()

    def pump() -> None:
        try:
            for event in StreamSession(handle, last_event_id):
                loop.call_soon_threadsafe(queue.put_nowait, event)
        finally:
            # 正常结束与异常结束都要投递哨兵，否则消费者会永远等下去。
            loop.call_soon_threadsafe(queue.put_nowait, _SENTINEL)

    threading.Thread(target=pump, name="apexpilot-stream-pump", daemon=True).start()

    while True:
        item = await queue.get()
        if item is _SENTINEL:
            return
        yield item  # type: ignore[misc] - 哨兵已在上面排除
