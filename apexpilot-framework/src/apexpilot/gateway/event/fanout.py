"""把总线上的事件分发给订阅者：非阻塞、有界队列、按类别处理背压。

**为什么分发必须非阻塞**：``EventBus.publish()`` 在业务主流程里跑。订阅者若阻塞它，
等于让一个连不上网的客户端决定整个应用的吞吐——故障现象是「服务突然整体变慢」，
根因在外网连接，极难定位（规格 §2 判断点 2）。

**为什么用 deque + 轮询**而不是 ``asyncio.Queue`` / ``call_soon_threadsafe``：
handler 是同步的，可能在任意线程被调；而 SSE 生成器在事件循环里。跨线程写队列要么
需要持有 loop 引用（shutdown 阶段易炸），要么不安全。代价是推送延迟上限 = 轮询间隔
（默认 20ms），对事件通知足够。
"""

from __future__ import annotations

import threading
from collections import deque
from typing import Any, Optional

from apexpilot.kernel.event import Event, EventKind

from .models import DeliveryPolicy, EventStats, PolicyOf, default_policy_of, matches_topic

__all__ = ("EventFanout", "Subscriber")


class Subscriber:
    """一个订阅者的队列与状态。只由 ``EventFanout`` 创建。"""

    __slots__ = ("closed", "dropped", "lock", "queue", "queue_size", "topics")

    def __init__(self, topics: tuple[str, ...], queue_size: int) -> None:
        self.topics = topics
        self.queue_size = queue_size
        self.queue: deque[Event] = deque()
        self.closed = False
        self.dropped = 0
        # 每个订阅者一把锁：deliver 可能与多个 publish 线程并发写同一条队列，
        # 而「检查长度 + append」不是原子操作（deque 本身原子的是单次 append）
        self.lock = threading.Lock()

    def __repr__(self) -> str:  # pragma: no cover - 排障用
        return (
            f"Subscriber(topics={list(self.topics)}, queued={len(self.queue)}, "
            f"closed={self.closed}, dropped={self.dropped})"
        )


class EventFanout:
    """订阅者登记簿 + 分发器。线程安全，无外部依赖。"""

    __slots__ = (
        "_delivered",
        "_dropped",
        "_dropped_by_kind",
        "_dropped_by_topic",
        "_lock",
        "_overflowed",
        "_policy_of",
        "_queue_size",
        "_subs",
    )

    def __init__(
        self,
        *,
        queue_size: int = 256,
        policy_of: Optional[PolicyOf] = None,
    ) -> None:
        if queue_size < 1:
            raise ValueError(f"queue_size 至少为 1，当前 {queue_size}")
        self._queue_size = queue_size
        self._policy_of: PolicyOf = policy_of or default_policy_of
        self._subs: dict[int, Subscriber] = {}
        self._lock = threading.Lock()
        self._delivered = 0
        self._dropped = 0
        self._dropped_by_kind = 0
        self._dropped_by_topic = 0
        self._overflowed = 0

    # ------------------------------------------------------------------ 登记
    def attach(self, topics: tuple[str, ...]) -> Subscriber:
        sub = Subscriber(topics, self._queue_size)
        with self._lock:
            self._subs[id(sub)] = sub
        return sub

    def detach(self, sub: Subscriber) -> None:
        """注销。幂等：流结束时调一次，异常路径也会调一次。"""
        with self._lock:
            self._subs.pop(id(sub), None)

    def is_closed(self, sub: Subscriber) -> bool:
        return sub.closed

    # ------------------------------------------------------------------ 分发
    def policy_for(self, event: Event) -> tuple[DeliveryPolicy, str]:
        """返回 ``(投递策略, 依据)``。依据是 ``"kind"`` 或 ``"topic"``。

        **显式 kind 优先，前缀兜底，两者不投票**：两套规则同时生效时，一旦发生丢弃
        没人能说清是哪条规则决定的，而那正是排查最需要的信息（规格判断点 1）。
        """
        if event.kind is not None:
            policy = (
                DeliveryPolicy.AT_MOST_ONCE
                if event.kind is EventKind.TELEMETRY
                else DeliveryPolicy.AT_LEAST_ONCE
            )
            return policy, "kind"
        return self._policy_of(event.type), "topic"

    def deliver(self, event: Event) -> None:
        """``EventBus`` 的 handler：**只入队，不等待任何人**。"""
        with self._lock:
            subs = tuple(self._subs.values())

        policy, basis = self.policy_for(event)
        queued = 0
        for sub in subs:
            if not matches_topic(sub.topics, event.type):
                continue
            with sub.lock:
                if sub.closed:
                    continue
                if len(sub.queue) >= sub.queue_size:
                    if policy is DeliveryPolicy.AT_MOST_ONCE:
                        sub.queue.popleft()
                        sub.dropped += 1
                        with self._lock:
                            self._dropped += 1
                            # 记下「按谁判的」：出问题时先看这个，才知道该改 kind 还是改主题名
                            if basis == "kind":
                                self._dropped_by_kind += 1
                            else:
                                self._dropped_by_topic += 1
                    else:
                        # 至少一次：断开比「悄悄丢几条」诚实——客户端会带 Last-Event-ID 回来
                        sub.closed = True
                        with self._lock:
                            self._overflowed += 1
                        continue
                sub.queue.append(event)
                queued += 1

        if queued:
            with self._lock:
                self._delivered += queued

    def drain(self, sub: Subscriber) -> list[Event]:
        """取走当前队列。非阻塞；队列空时返回空列表。"""
        with sub.lock:
            if not sub.queue:
                return []
            items = list(sub.queue)
            sub.queue.clear()
            return items

    def pending(self, sub: Subscriber) -> int:
        with sub.lock:
            return len(sub.queue)

    # ------------------------------------------------------------------ 观测
    def stats(self) -> EventStats:
        with self._lock:
            return EventStats(
                subscribers=len(self._subs),
                delivered=self._delivered,
                dropped=self._dropped,
                overflowed=self._overflowed,
                dropped_by_kind=self._dropped_by_kind,
                dropped_by_topic=self._dropped_by_topic,
            )

    def snapshot(self) -> dict[str, Any]:  # pragma: no cover - 调试用
        with self._lock:
            return {
                "subscribers": [sub.__repr__() for sub in self._subs.values()],
                **self.stats().as_dict(),
            }
