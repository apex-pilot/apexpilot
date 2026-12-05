"""事件网关的错误。

全是「调用方传错了」（topic 不在白名单、Last-Event-ID 不是数字），所以继承
``ValueError``：这类错误该回 400，不该被当成服务端故障去报警。

运行时故障（订阅者因背压被断）**不在这里**——它不是一个错误，是流的正常结束，
用响应头 ``x-event-closed: overflow`` 告知。
"""

from __future__ import annotations

__all__ = (
    "EventGatewayError",
    "InvalidLastEventIdError",
    "TopicNotAllowedError",
)


class EventGatewayError(ValueError):
    """事件网关的配置或入参非法。"""


class TopicNotAllowedError(EventGatewayError):
    """订阅了白名单外的事件主题。

    默认拒绝是故意的：``EventBus`` 支持 ``subscribe("*")``，但那是**内部**能力。
    对外暴露通配等于把工具调用、模型记账、别的租户 id 全部广播出去。
    """

    def __init__(self, topic: str, allowed: tuple[str, ...] = ()) -> None:
        hint = f"（允许的前缀：{list(allowed)}）" if allowed else "（未配置任何允许主题）"
        super().__init__(f"事件主题 {topic!r} 不允许对外订阅{hint}")
        self.topic = topic
        self.allowed = allowed


class InvalidLastEventIdError(EventGatewayError):
    """``Last-Event-ID`` 不是合法的 offset。

    与 ``agentkit/stream`` 的同名错误口径一致，但**不禁止 0**：那边 ``-1`` 表示
    「从头」，这里 ``0`` 表示「还没收到任何一条」。两套游标混用会让人少读或重读一条，
    所以在各自命名空间里各自定义。
    """

    def __init__(self, raw: object) -> None:
        super().__init__(f"Last-Event-ID 必须是 >= 0 的整数 offset，当前为 {raw!r}")
        self.raw = raw
