"""跨进程中继的 SPI。**只有协议，没有实现**。

为什么不做实现：Redis / Kafka / NATS 的投递语义各不相同（至少一次 vs 恰好一次、
顺序保证的边界在哪），把任何一个做进 SDK 等于替宿主选中间件，也与「零依赖可
嵌入」冲突。多实例部署时由宿主注入一个实现，内核与网关不感知。

形状只有两个方法：转发出去、接收进来。不要在这里加 ack / 重试 / 消费组——那些
是具体中间件的模型，一旦进 SPD 接口，所有实现都得为一个它不支持的特性做空实现。
"""

from __future__ import annotations

from typing import Callable, Protocol, runtime_checkable

from apexpilot.kernel.event import Event

__all__ = ("EventRelay",)


@runtime_checkable
class EventRelay(Protocol):
    """把本实例的事件转发给其他实例，并把别处的事件收进来。"""

    def publish(self, event: Event) -> None:
        """转发一条事件到共享通道。

        实现应是尽力而为的：失败不要抛到发布方（那条事件对本进程而言已经投递完了）。
        """
        ...  # pragma: no cover - 协议声明

    def subscribe(self, handler: Callable[[Event], None]) -> None:
        """注册接收端。handler 必须是**非阻塞**的：它可能在中间件的回调线程里跑。"""
        ...  # pragma: no cover - 协议声明
