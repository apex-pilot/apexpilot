"""通道协议与一个标准库实现。

``Channel`` 只有 ``send`` 一个方法：收消息是宿主 HTTP 层的事（还要验签、限流），
连接器只负责把统一模型交回去。
"""

from __future__ import annotations

from typing import Any, Mapping, Protocol, runtime_checkable

from .models import OutboundMessage

__all__ = ("Channel", "EchoChannel")


@runtime_checkable
class Channel(Protocol):
    """一个出站通道。

    ``send`` 抛异常即视为通道故障（连接器会记一次失败并可能熔断）；
    返回 ``None`` 表示通道不提供消息 id，不算失败。
    """

    name: str

    async def send(
        self, message: OutboundMessage, *, headers: Mapping[str, str]
    ) -> str | None: ...


class EchoChannel:
    """标准库实现的通道：把消息收进内存并返回编号。

    ``fail=True`` 时抛错——demo 与面板靠它演示熔断打开/半开恢复。
    它**不是**生产适配器，别拿它当邮件客户端的模板。
    """

    __slots__ = ("calls", "fail", "name", "sent")

    def __init__(self, name: str = "echo") -> None:
        self.name = name
        self.fail = False
        self.calls = 0
        self.sent: list[tuple[OutboundMessage, dict[str, str]]] = []

    async def send(self, message: OutboundMessage, *, headers: Mapping[str, str]) -> str | None:
        self.calls += 1
        if self.fail:
            raise RuntimeError("通道返回 500（演示用，故意制造故障）")
        self.sent.append((message, dict(headers)))
        return f"{self.name}-{len(self.sent)}"

    def __repr__(self) -> str:
        return f"EchoChannel(name={self.name!r}, sent={len(self.sent)}, calls={self.calls})"

    def snapshot(self) -> dict[str, Any]:
        return {"name": self.name, "sent": len(self.sent), "calls": self.calls, "fail": self.fail}
