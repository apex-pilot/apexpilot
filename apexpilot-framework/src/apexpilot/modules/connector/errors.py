"""连接器的错误。

继承 ``ValueError``：这几类都是**调用方传错了**（通道名拼错、消息字段缺失），
而不是运行时故障。运行时故障（对方 500、熔断打开）走 ``DeliveryResult``，
不抛异常——两类的区别见规格 §2 判断点 5。
"""

from __future__ import annotations

__all__ = (
    "ConnectorError",
    "DuplicateChannelError",
    "InvalidMessageError",
    "UnknownChannelError",
)


class ConnectorError(ValueError):
    """连接器配置或入参非法。"""


class InvalidMessageError(ConnectorError):
    """消息字段不合法（缺 channel / external_id，或 text 与附件都为空）。

    单独一类是为了让 HTTP 层能明确回 400：这类错误是「你传错了」，
    而不是「对方通道挂了」。
    """


class UnknownChannelError(ConnectorError):
    """通道未注册。

    通道名拼错是开发期错误，必须显式抛出来。如果返回 ``ok=False``，
    调用方会以为「对方挂了」而去重试，实际问题在自己代码里。
    """


class DuplicateChannelError(ConnectorError):
    """同一个通道名注册两次。后者会静默覆盖前者，凭证也可能跟着换掉，必须挡掉。"""
