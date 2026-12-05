"""事件与检查点的原子提交。

断线续推要「不重不漏」，重连的起点是「某条事件之后」，所以事件必须落库；
而事件与检查点必须**同一次写入**完成——分两次写、中间崩掉，就会出现
「检查点说节点已完成、订阅者却永远收不到那条 ``node_end``」。

原子性怎么保证是存储层的事：内存版一把锁，SQL 版一个事务。上层只认协议。
"""

from __future__ import annotations

import threading
from dataclasses import replace
from typing import Protocol, Sequence, runtime_checkable

from apexpilot.kernel.event import Event

from ..checkpoint import Checkpoint, CheckpointStore

__all__ = ("ExecutionStore", "MemoryExecutionStore")


@runtime_checkable
class ExecutionStore(Protocol):
    """事件存储 + 与检查点的原子提交。

    ``offset`` 按 ``thread_id`` 独立编号，从 0 递增。每线程独立序列而不是全局共享，
    是因为续推的坐标天然属于某个执行线程：全局 offset 会让「另一条线程的事件」
    插进本线程的序列里，消费者按 offset 续推时会读到不相干的内容。
    """

    @property
    def checkpoints(self) -> CheckpointStore:
        """底层检查点存储。用于校验「事件存储与执行体是否同源」。"""
        ...

    def append(self, thread_id: str, event: Event) -> int:
        """追加一条独立事件（如 ``run_start``），返回其 offset。"""
        ...

    def commit_node(self, thread_id: str, event: Event, checkpoint: Checkpoint) -> int:
        """**原子**写入一条事件与一个检查点，返回事件 offset。

        检查点的 ``event_offset`` 由实现方填成这次写入的 offset——
        调用方给的那个值会被覆盖，因为它写的时候还不知道 offset 是多少。
        """
        ...

    def read_since(self, thread_id: str, offset: int, limit: int) -> Sequence[tuple[int, Event]]:
        """读 ``offset`` **之后**的至多 ``limit`` 条事件，连同各自的 offset 返回。"""
        ...

    def latest_offset(self, thread_id: str) -> int:
        """最新一条事件的 offset；尚无事件时返回 ``-1``。"""
        ...

    def wait_for_events(
        self, thread_id: str, offset: int, timeout: float | None = None
    ) -> bool:
        """阻塞到「出现 offset 之后的事件」或超时。返回是否等到了新事件。"""
        ...

    def wake(self, thread_id: str) -> None:
        """唤醒等待该线程事件的订阅者。

        执行体结束时必须调它：订阅者可能正阻塞等新事件，没人叫醒就会一直挂到超时，
        看起来像卡死。
        """
        ...


class MemoryExecutionStore:
    """进程内实现：一把条件变量同时管并发与等待。

    只适合单进程调试与测试——进程一重启事件就没了。要在重启后仍能续推，换成
    共享存储（SQL / 消息队列）并实现同一个协议即可，上层代码不变。
    """

    def __init__(self, checkpoints: CheckpointStore) -> None:
        self._checkpoints = checkpoints
        self._events: dict[str, list[Event]] = {}
        self._cond = threading.Condition(threading.Lock())

    @property
    def checkpoints(self) -> CheckpointStore:
        return self._checkpoints

    # ---------------------------------------------------------------- 写入
    def append(self, thread_id: str, event: Event) -> int:
        with self._cond:
            bucket = self._events.setdefault(thread_id, [])
            bucket.append(event)
            offset = len(bucket) - 1
            self._cond.notify_all()
            return offset

    def commit_node(self, thread_id: str, event: Event, checkpoint: Checkpoint) -> int:
        with self._cond:
            bucket = self._events.setdefault(thread_id, [])
            bucket.append(event)
            offset = len(bucket) - 1
            # 事件与检查点在同一个临界区里写完：要么都在，要么都不在。
            self._checkpoints.save(replace(checkpoint, event_offset=offset))
            self._cond.notify_all()
            return offset

    # ---------------------------------------------------------------- 读取
    def read_since(self, thread_id: str, offset: int, limit: int) -> Sequence[tuple[int, Event]]:
        with self._cond:
            bucket = self._events.get(thread_id, ())
            start = offset + 1
            if limit <= 0 or start >= len(bucket):
                return ()
            stop = min(start + limit, len(bucket))
            return tuple((index, bucket[index]) for index in range(start, stop))

    def latest_offset(self, thread_id: str) -> int:
        with self._cond:
            return len(self._events.get(thread_id, ())) - 1

    # ---------------------------------------------------------------- 等待
    def wait_for_events(self, thread_id: str, offset: int, timeout: float | None = None) -> bool:
        with self._cond:
            return self._cond.wait_for(
                lambda: len(self._events.get(thread_id, ())) - 1 > offset,
                timeout=timeout,
            )

    def wake(self, thread_id: str) -> None:
        with self._cond:
            self._cond.notify_all()

    # ---------------------------------------------------------------- 维护
    def history(self, thread_id: str) -> tuple[Event, ...]:
        """该线程的全部事件，仅供调试与测试。"""
        with self._cond:
            return tuple(self._events.get(thread_id, ()))

    def clear(self) -> None:
        with self._cond:
            self._events.clear()
            self._cond.notify_all()
