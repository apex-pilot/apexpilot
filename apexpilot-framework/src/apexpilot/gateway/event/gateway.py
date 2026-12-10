"""事件网关的门面：把 ``EventBus`` 与分发器装在一起。

对外只暴露四件事：订阅（流）、发布（透传）、统计、关闭。

**为什么发布也过网关**：demo 与面板需要「造一条事件看看订阅端能不能收到」，
而直接 ``bus.publish`` 会绕开白名单与统计。透传一层顺便把租户字段与白名单
检查集中在一个地方，将来加审计也只需改这里。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator, Mapping, Optional

from apexpilot.kernel.event import WILDCARD, Event, EventBus, EventKind

from .errors import InvalidLastEventIdError, TopicNotAllowedError
from .fanout import EventFanout, Subscriber
from .models import EventStats, PolicyOf, SubscriberConfig, covers, matches_topic

__all__ = ("EventGateway", "parse_offset")


def parse_offset(raw: Optional[str | int]) -> int:
    """把 ``Last-Event-ID`` 解析成 offset（0 表示「还没收到任何一条」）。

    与 ``agentkit/stream`` 的口径不同：那边 ``-1`` 表示从头，这里 ``0`` 表示从头。
    两套游标混用会让人少读或重读一条，所以各自定义、各自测试（规格 §5）。
    """
    if raw is None:
        return 0
    if isinstance(raw, int) and not isinstance(raw, bool):
        if raw < 0:
            raise InvalidLastEventIdError(raw)
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return 0
        if text.isdigit():
            return int(text)
    raise InvalidLastEventIdError(raw)


class EventGateway:
    """一个应用一个实例（不持有模块级状态）。"""

    __slots__ = (
        "_allowed",
        "_batch_size",
        "_bus",
        "_closed",
        "_fanout",
        "_poll_interval",
        "_rejected",
        "_require_scope",
    )

    def __init__(
        self,
        bus: EventBus,
        *,
        allowed_topics: tuple[str, ...] = (),
        queue_size: int = 256,
        poll_interval: float = 0.02,
        batch_size: int = 100,
        require_scope: str = "event:subscribe",
        policy_of: Optional[PolicyOf] = None,
    ) -> None:
        if queue_size < 1:
            raise ValueError(f"queue_size 至少为 1，当前 {queue_size}")
        if poll_interval <= 0:
            raise ValueError(f"poll_interval 必须为正数，当前 {poll_interval}")
        if batch_size < 1:
            raise ValueError(f"batch_size 至少为 1，当前 {batch_size}")
        self._bus = bus
        self._allowed = tuple(allowed_topics)
        self._poll_interval = poll_interval
        self._batch_size = batch_size
        self._require_scope = require_scope
        self._fanout = EventFanout(queue_size=queue_size, policy_of=policy_of)
        self._rejected = 0
        self._closed = False
        # 通配订阅：过滤在分发器里做（按订阅者的 topics）。
        # 为什么不用逐 topic 注册：订阅者是动态的，逐 topic 注册/注销会与
        # publish 并发修同一张表，漏一个就是一个订阅者永远收不到。
        bus.subscribe(WILDCARD, self._fanout.deliver)

    # ------------------------------------------------------------------ 属性
    @property
    def replay_available(self) -> bool:
        """有 store 才能补课。无 store 时对外如实告知（响应头 ``x-event-replay: none``）。"""
        return self._bus.has_store()

    @property
    def require_scope(self) -> str:
        return self._require_scope

    def allowed_topics(self) -> tuple[str, ...]:
        return self._allowed

    # ------------------------------------------------------------------ 白名单
    def validate_topics(self, raw: str | None) -> tuple[str, ...]:
        """把 ``topics=a,b`` 解析成元组并逐个校验白名单。

        默认拒绝：未配置 ``allowed_topics`` 时**什么都订阅不了**（而不是什么都能订）。
        通配符 ``*`` 一律拒——它是内部能力（审计/调试），对外暴露等于全量泄露。
        """
        names = tuple(part.strip() for part in (raw or "").split(",") if part.strip())
        if not names:
            raise TopicNotAllowedError("*", self._allowed)
        for name in names:
            if name == WILDCARD or not self._allowed or not any(
                covers(prefix, name) for prefix in self._allowed
            ):
                self._rejected += 1
                raise TopicNotAllowedError(name, self._allowed)
        return names

    # ------------------------------------------------------------------ 订阅
    def subscribe(
        self, topics: tuple[str, ...], *, config: Optional[SubscriberConfig] = None
    ) -> Subscriber:
        """登记一个订阅者。调用方必须保证最终 ``detach``（流用 finally 做）。"""
        if config is not None and config.topics != topics:
            raise ValueError("config.topics 与参数 topics 不一致")
        return self._fanout.attach(topics)

    def detach(self, sub: Subscriber) -> None:
        self._fanout.detach(sub)

    # ------------------------------------------------------------------ 流
    async def astream_events(
        self,
        *,
        topics: tuple[str, ...],
        cursor: int = 0,
        tenant: Optional[str] = None,
        poll_interval: Optional[float] = None,
        sub: Optional[Subscriber] = None,
    ) -> AsyncIterator[Event]:
        """产出**事件对象**：SSE 与 WS 共用这一条流（Q-16）。

        为什么把循环抽出来：两套传输各写一遍，迟早出现「SSE 会补课、WS 不会」这种
        只在某类客户端上复现的差异，而它看起来像"网络偶发"。补课、实时轮询、
        背压断开、租户过滤，只允许有一份实现。

        补课与实时是**同一条流**：订阅者不会在两者交界处感知到断开，这正是
        「至少一次」的实现方式——从 offset 继续，而不是「重新开始」。

        ``sub`` 允许调用方**提前**建好订阅者（``subscribe()``）：接入点与消费点分开时
        （宿主的连接处理先登记订阅、再由推送任务消费），这中间产生的事件不能丢——而
        订阅若等到流开始迭代才发生，那个窗口里的事件已经分发过去了。
        流结束时仍然注销它（``detach`` 是幂等的，调用方自己再调一次也无害）。
        """
        if sub is None:
            sub = self.subscribe(topics)
        elif tuple(sub.topics) != tuple(topics):
            raise ValueError(
                f"传入的订阅者 topics={tuple(sub.topics)} 与参数 topics={tuple(topics)} 不一致"
            )
        interval = poll_interval if poll_interval is not None else self._poll_interval
        batch = self._batch_size
        try:
            # 1) 补课：只读一次能读到的，读不完就交给下一轮（防一次连接吃光内存）
            while self.replay_available:
                events = self._bus.read_with_offsets(cursor, batch)
                if not events:
                    break
                for event in events:
                    cursor = event.offset
                    if not matches_topic(topics, event.type) or not _tenant_ok(event, tenant):
                        continue
                    yield event
                if len(events) < batch:
                    break

            # 2) 实时：轮询 drain（见规格 §4 的线程模型取舍）
            while True:
                items = self._fanout.drain(sub)
                if items:
                    for event in items:
                        cursor = max(cursor, event.offset)
                        if not matches_topic(topics, event.type) or not _tenant_ok(
                            event, tenant
                        ):
                            continue
                        yield event
                    continue
                if self._fanout.is_closed(sub):
                    # 背压断开：流正常结束，客户端带 Last-Event-ID 回来即可
                    return
                await asyncio.sleep(interval)
        finally:
            # 不注销就是漏一个 handler：每次断线漏一个，内存随重连次数线性上涨
            self._fanout.detach(sub)

    async def stream(
        self,
        *,
        topics: tuple[str, ...],
        cursor: int = 0,
        tenant: Optional[str] = None,
        poll_interval: Optional[float] = None,
    ) -> AsyncIterator[bytes]:
        """SSE 字节流 = ``astream_events`` + SSE 编码。

        编码只做一件事：把 ``offset`` 放进 ``id:``，客户端原样当 ``Last-Event-ID``
        发回来即可续推。
        """
        async for event in self.astream_events(
            topics=topics, cursor=cursor, tenant=tenant, poll_interval=poll_interval
        ):
            yield _frame(event)

    # ------------------------------------------------------------------ 发布
    def publish(
        self,
        topic: str,
        payload: Mapping[str, Any],
        *,
        kind: Optional[EventKind] = None,
    ) -> Event:
        """透传到总线。主题同样过白名单：不允许用它往内部频道写事件。

        ``kind`` 一并透传：发布方在这里显式声明「它只是打点」，就不用靠主题命名约定
        去表达投递语义（改名不会静默改掉保证）。
        """
        names = self.validate_topics(topic)
        return self._bus.publish(names[0], payload, kind=kind)

    # ------------------------------------------------------------------ 观测
    def stats(self) -> dict[str, Any]:
        stats: EventStats = self._fanout.stats()
        payload = stats.as_dict()
        payload["rejected"] = self._rejected
        payload["replay"] = "offset" if self.replay_available else "none"
        payload["allowed_topics"] = list(self._allowed)
        return payload

    def close(self) -> None:
        """摘掉总线订阅。幂等——应用 shutdown 与测试清理都会调。"""
        if self._closed:
            return
        self._closed = True
        self._bus.unsubscribe(WILDCARD, self._fanout.deliver)

    def __enter__(self) -> "EventGateway":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


# ---------------------------------------------------------------------- 内部


def _tenant_ok(event: Event, tenant: Optional[str]) -> bool:
    """租户过滤：只放行「无租户字段」或「本主体租户」的事件。

    ``tenant is None``（主体没绑租户）时只能看无租户事件——否则任何一张没有租户
    的 token 都能看到全部租户的事件，``isolated`` 拓扑在事件层等于没做。
    """
    value = event.payload.get("tenant") or event.payload.get("tenant_id")
    if value is None:
        return True
    return tenant is not None and str(value) == tenant


def _frame(event: Event) -> bytes:
    """编一帧 SSE。

    ``id:`` 承载 offset，客户端把它原样当 ``Last-Event-ID`` 发回来即可续推。
    offset 为 0（没配 store）时**不发 id 行**：发一个假的会让客户端以为能续推。
    """
    head = f"id: {event.offset}\n" if event.offset else ""
    body = json.dumps(
        {
            "type": event.type,
            "event_id": event.event_id,
            "timestamp": event.timestamp,
            "payload": dict(event.payload),
        },
        ensure_ascii=False,
    )
    return f"{head}event: event\ndata: {body}\n\n".encode("utf-8")
