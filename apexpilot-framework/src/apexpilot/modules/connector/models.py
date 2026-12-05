"""通用消息模型。

只保留**跨通道都成立**的字段（规格 §2 判断点 1）：谁发的、发在哪、说了什么、
什么时候、附件在哪、是不是回复某条。通道私有的东西（飞书的 chat_type、邮件的 cc、
Slack 的 blocks）放 ``raw``，要以通道特有方式读它的人自己知道在读哪一家。

两个模型都在构造期校验到底：装配到一半才发现 ``external_id`` 是空串，
代价是去重静默失效（每一条都被当成新消息）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

from .errors import InvalidMessageError

__all__ = (
    "Attachment",
    "DeliveryResult",
    "InboundMessage",
    "OutboundMessage",
    "ReceiveResult",
)


def _require_text(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidMessageError(f"{field_name} 必须是非空字符串，当前为 {value!r}")
    return value.strip()


def _freeze(raw: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """拷一份并冻结。

    同一个消息会交给多个处理器，可变的 ``raw`` 等于让先跑的改掉后跑看到的。
    """
    return MappingProxyType(dict(raw or {}))


@dataclass(frozen=True)
class Attachment:
    """附件**只传引用**，不传字节（判断点 6）。

    ``uri`` 可以是 https、s3、或宿主自己的路径方案——SDK 不解释它，
    只负责原样传给通道。
    """

    uri: str
    name: str = ""
    mime: str = ""
    size: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "uri", _require_text(self.uri, "attachment.uri"))
        if self.size < 0:
            raise InvalidMessageError(f"attachment.size 不能为负，当前 {self.size}")


@dataclass(frozen=True)
class InboundMessage:
    """一条从外部通道收进来的消息。"""

    channel: str
    #: 通道内唯一 id。**重试时必须相同**，它是幂等的唯一依据。
    external_id: str
    sender: str = ""
    text: str = ""
    thread_id: str | None = None
    attachments: tuple[Attachment, ...] = ()
    #: 通道侧时间（epoch 秒）。``None`` 表示通道没给，不要用收件时间假装是它。
    #: **当前无人读取**（审计 2026-12-05）：重复投递判定用的是 ``receive()`` 返回的
    #: ``first_seen_at``，不是这个字段。保留是 ABI 口径（删公开字段属不兼容变更），
    #: 两者语义重叠这件事记在审计报告里。
    received_at: float | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "channel", _require_text(self.channel, "channel"))
        object.__setattr__(self, "external_id", _require_text(self.external_id, "external_id"))
        object.__setattr__(self, "attachments", tuple(self.attachments))
        object.__setattr__(self, "raw", _freeze(self.raw))
        if not self.text.strip() and not self.attachments:
            raise InvalidMessageError("入站消息 text 与 attachments 不能同时为空")

    @property
    def key(self) -> str:
        """去重键：``channel:external_id``。

        带通道前缀不是装饰：两家通道的消息 id 各自生成，很可能撞上同一个字符串。
        只按 external_id 去重会把另一家的消息当成本家的重复投递丢掉。
        """
        return f"{self.channel}:{self.external_id}"


@dataclass(frozen=True)
class OutboundMessage:
    """一条要发出去的消息。"""

    text: str = ""
    attachments: tuple[Attachment, ...] = ()
    thread_id: str | None = None
    #: 回复哪条入站消息的 ``external_id``；不填表示新开一条。
    reply_to: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "attachments", tuple(self.attachments))
        object.__setattr__(self, "raw", _freeze(self.raw))
        if not self.text.strip() and not self.attachments:
            raise InvalidMessageError("出站消息 text 与 attachments 不能同时为空")


@dataclass(frozen=True)
class ReceiveResult:
    """收到一条消息的结果。

    ``duplicate=True`` 是**正常结果**，不是错误：Webhook 重试是常态，
    报错会让发送方继续重试，最终变成重试风暴。
    """

    accepted: bool
    duplicate: bool
    key: str
    #: 首次看见的时间；``duplicate=True`` 时给出，便于排障「它到底什么时候来的」。
    first_seen_at: float | None = None


@dataclass(frozen=True)
class DeliveryResult:
    """一次投递的结果。运行时故障一律用这个表达，不抛异常。"""

    ok: bool
    channel: str
    external_id: str | None = None
    #: 真正调了几次通道。熔断打开时为 0——那说明请求根本没发出去。
    attempts: int = 1
    #: 纯代号（``circuit_open`` / ``credential`` / ``channel_error``），不带冒号。
    error_code: str | None = None
    #: 原始异常文本：代号给人分类，原文给排障。
    error: str | None = None
    #: 投递结束时的熔断状态快照。
    circuit: str = "closed"
