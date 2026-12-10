"""事件网关的数据模型。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Callable, Sequence

__all__ = (
    "DeliveryPolicy",
    "EventStats",
    "SubscriberConfig",
    "default_policy_of",
)


class DeliveryPolicy(StrEnum):
    """投递语义。直接对应 Q-13 的任何一类事件。"""

    #: 「至少一次」：队列满时断开订阅者，让它带 Last-Event-ID 重连补课。
    AT_LEAST_ONCE = "at_least_once"
    #: 「最多一次」：队列满时丢最旧的一条。观测数据不需要完整性。
    AT_MOST_ONCE = "at_most_once"


#: 按前缀判定类别。``telemetry.`` / ``metric.`` / ``trace.`` 是观测数据，其余算 domain。
_TELEMETRY_PREFIXES = ("telemetry.", "metric.", "metrics.", "trace.", "log.")


def default_policy_of(topic: str) -> DeliveryPolicy:
    """默认分类规则：前缀命中观测类就是「最多一次」，其余「至少一次」。

    为什么用前缀而不是白名单：主题是业务自己起的名字，SDK 无法穷举；前缀约定
    足够区分「订单已创建」（丢不起）与「一条耗时打点」（丢了无所谓）。
    需要其它规则就在构造时注入 ``policy_of``。
    """
    return (
        DeliveryPolicy.AT_MOST_ONCE
        if topic.startswith(_TELEMETRY_PREFIXES)
        else DeliveryPolicy.AT_LEAST_ONCE
    )


@dataclass(frozen=True)
class SubscriberConfig:
    """一个订阅者的配置。``topics`` 已在网关层校验过白名单。"""

    topics: tuple[str, ...]
    queue_size: int = 256
    #: 推送延迟上限：SSE 生成器按这个间隔轮询队列（见规格 §4 的线程模型取舍）。
    poll_interval: float = 0.02

    def __post_init__(self) -> None:
        object.__setattr__(self, "topics", tuple(self.topics))
        if not self.topics:
            raise ValueError("topics 不能为空（要全量请显式给允许的前缀）")
        if self.queue_size < 1:
            raise ValueError(f"queue_size 至少为 1，当前 {self.queue_size}")
        if self.poll_interval <= 0:
            raise ValueError(f"poll_interval 必须为正数，当前 {self.poll_interval}")


@dataclass(frozen=True)
class EventStats:
    """网关累计观测值。

    ``delivered`` 是「推给订阅者的条数」，不是「落库的条数」——同一事件被 3 个
    订阅者收到就是 3。把它们混为一个数，面板上就永远算不出「有没有人在消费」。
    """

    subscribers: int = 0
    delivered: int = 0
    dropped: int = 0
    overflowed: int = 0
    rejected: int = 0
    #: ``dropped`` 里按事件显式声明的 ``kind`` 判定丢弃的条数
    dropped_by_kind: int = 0
    #: ``dropped`` 里按主题前缀兜底判定丢弃的条数
    dropped_by_topic: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "subscribers": self.subscribers,
            "delivered": self.delivered,
            "dropped": self.dropped,
            "overflowed": self.overflowed,
            "rejected": self.rejected,
            "dropped_by_kind": self.dropped_by_kind,
            "dropped_by_topic": self.dropped_by_topic,
        }


PolicyOf = Callable[[str], DeliveryPolicy]
Topics = Sequence[str]


def covers(prefix: str, event_type: str) -> bool:
    """``prefix`` 是否覆盖 ``event_type``。**真前缀**，两种写法都支持。

    - ``"domain.order"`` → 命中 ``domain.order`` 与 ``domain.order.created``，不命中 ``domainx``
    - ``"domain."``（显式带点）→ 命中 ``domain.order``，不命中 ``domainx``
    - ``"*"`` → 全量，只给宿主自己的内部订阅者用

    写成「等于 或 以 ``prefix + '.'`` 开头」而不是裸 ``startswith``：裸前缀会让
    ``domain`` 命中 ``domainx``；而漏掉尾点写法，订阅方按文档写了 ``"domain."``
    就会一条都收不到（**实测踩过**：白名单接受 ``"domain."``，分发却不认）。

    ``"*"`` 与上面两条不同：它绕过主题判断，给「宿主的全局通道」这类订阅者用
    ——宿主的数据流里事件名不成体系（``FILE_CHANGED`` 与 ``task.started`` 并存），
    逐命名空间列举既写不全也会随新增事件悄悄漏推。对外部订阅者这条走不到：
    ``validate_topics`` 先拒掉 ``*``，拒绝发生在白名单那一关。
    """
    if prefix == "*":
        return True
    if prefix.endswith("."):
        return event_type.startswith(prefix)
    return event_type == prefix or event_type.startswith(f"{prefix}.")


def matches_topic(topics: Topics, event_type: str) -> bool:
    """订阅者 ``topics`` 是否覆盖某事件。

    补课（读 store）与实时（读队列）两条路径**必须用同一个判断**——只在一处过滤，
    就会出现「补课漏推」或「实时多推」，而两者在面板上看起来都只是「多了几条」。
    """
    return any(covers(topic, event_type) for topic in topics)
