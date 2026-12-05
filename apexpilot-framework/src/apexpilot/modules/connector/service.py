"""连接器服务：注册通道、接收入站、按通道投递。

两类失败严格分开（规格 §2 判断点 5）：

- **配置错误抛异常**（通道未注册、消息非法）——那是开发期错误，静默返回失败会让它
  一直错到线上；
- **运行时故障返回结果**（对方 500、熔断打开、凭证过期）——调用方要基于结果做决策，
  用异常逼它 try/except 只会让它写成 ``except Exception: pass``。
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

from apexpilot.gateway.tool_bridge.credentials import CredentialProvider

from .channel import Channel
from .circuit import CircuitBreaker
from .dedupe import DedupeStore, InMemoryDedupe
from .errors import DuplicateChannelError, UnknownChannelError
from .models import DeliveryResult, InboundMessage, OutboundMessage, ReceiveResult

__all__ = ("ConnectorService",)

#: 运行时故障代号。纯代号，不带冒号；日志里写成 ``circuit_open: 详情``。
ERR_CIRCUIT_OPEN = "circuit_open"
ERR_CREDENTIAL = "credential"
ERR_CHANNEL = "channel_error"


class ConnectorService:
    """连接器门面。一个实例对应一个应用，不持有模块级状态。"""

    __slots__ = (
        "_accepted",
        "_channels",
        "_circuit",
        "_credentials",
        "_dedupe",
        "_duplicate",
        "_failed",
        "_rejected",
        "_sent",
    )

    def __init__(
        self,
        *,
        dedupe: Optional[DedupeStore] = None,
        circuit: Optional[CircuitBreaker] = None,
    ) -> None:
        self._channels: dict[str, Channel] = {}
        self._credentials: dict[str, CredentialProvider] = {}
        self._dedupe = dedupe if dedupe is not None else InMemoryDedupe()
        self._circuit = circuit if circuit is not None else CircuitBreaker()
        self._accepted = 0
        self._duplicate = 0
        self._sent: dict[str, int] = {}
        self._failed: dict[str, int] = {}
        self._rejected: dict[str, int] = {}

    # ------------------------------------------------------------------ 装配
    def register(
        self,
        channel: Channel,
        *,
        credentials: Optional[CredentialProvider] = None,
    ) -> None:
        """注册一个通道。同名重复注册直接拒——静默覆盖会把凭证一起换掉。"""
        name = getattr(channel, "name", "")
        if not isinstance(name, str) or not name.strip():
            raise UnknownChannelError(f"通道的 name 必须是非空字符串，当前为 {name!r}")
        if name in self._channels:
            raise DuplicateChannelError(f"通道 {name!r} 已经注册过")
        self._channels[name] = channel
        if credentials is not None:
            self._credentials[name] = credentials

    def channels(self) -> tuple[str, ...]:
        return tuple(sorted(self._channels))

    def channel(self, name: str) -> Channel | None:
        return self._channels.get(name)

    def reset_circuit(self, channel: str | None = None) -> None:
        """复位熔断状态。

        运维上确实需要它：换好密钥、修好对端之后，没理由再等满 ``open_seconds``
        才恢复；调试面板也要能把状态清回 closed 再演一遍。
        """
        self._circuit.reset(channel)

    # ------------------------------------------------------------------ 入站
    def receive(self, message: InboundMessage) -> ReceiveResult:
        """接收入站消息。重复投递返回 ``duplicate=True``，**不抛异常**。"""
        first, seen_at = self._dedupe.mark(message.key)
        if first:
            self._accepted += 1
            return ReceiveResult(accepted=True, duplicate=False, key=message.key)
        self._duplicate += 1
        return ReceiveResult(
            accepted=False, duplicate=True, key=message.key, first_seen_at=seen_at
        )

    # ------------------------------------------------------------------ 出站
    async def deliver(self, channel_name: str, message: OutboundMessage) -> DeliveryResult:
        """按通道投递。运行时故障走 ``DeliveryResult``，配置错误抛 ``ConnectorError``。"""
        channel = self._channels.get(channel_name)
        if channel is None:
            known = ", ".join(self.channels()) or "（无）"
            raise UnknownChannelError(
                f"通道 {channel_name!r} 未注册（已注册：{known}）"
            )

        if not self._circuit.allow(channel_name):
            # 请求根本没发出去：attempts=0，也不计一次通道失败（不是通道的错）
            self._rejected[channel_name] = self._rejected.get(channel_name, 0) + 1
            return DeliveryResult(
                ok=False,
                channel=channel_name,
                attempts=0,
                error_code=ERR_CIRCUIT_OPEN,
                error=f"熔断打开中（{channel_name} 连续失败，已暂停投递）",
                circuit=self._circuit.state(channel_name),
            )

        headers: Mapping[str, str] = {}
        credentials = self._credentials.get(channel_name)
        if credentials is not None:
            try:
                headers = dict(credentials.headers_for(channel_name))
            except Exception as exc:  # noqa: BLE001 - 任何凭证失败都归为 credential
                # 不算一次通道失败：换密钥能解决，熔断解决不了
                self._failed[channel_name] = self._failed.get(channel_name, 0) + 1
                return DeliveryResult(
                    ok=False,
                    channel=channel_name,
                    attempts=0,
                    error_code=ERR_CREDENTIAL,
                    error=f"{type(exc).__name__}: {exc}",
                    circuit=self._circuit.state(channel_name),
                )

        try:
            external_id = await channel.send(message, headers=headers)
        except Exception as exc:  # noqa: BLE001 - 通道的任何异常都是 channel_error
            self._circuit.record_failure(channel_name)
            self._failed[channel_name] = self._failed.get(channel_name, 0) + 1
            return DeliveryResult(
                ok=False,
                channel=channel_name,
                attempts=1,
                error_code=ERR_CHANNEL,
                error=f"{type(exc).__name__}: {exc}",
                circuit=self._circuit.state(channel_name),
            )

        self._circuit.record_success(channel_name)
        self._sent[channel_name] = self._sent.get(channel_name, 0) + 1
        return DeliveryResult(
            ok=True,
            channel=channel_name,
            external_id=external_id,
            attempts=1,
            circuit=self._circuit.state(channel_name),
        )

    # ------------------------------------------------------------------ 观测
    def stats(self, channel: Optional[str] = None) -> dict[str, Any] | None:
        """``channel`` 为空返回全量视图；给了名字返回单通道视图（未注册返回 ``None``）。"""
        if channel is not None:
            if channel not in self._channels:
                return None
            return self._one(channel)
        return {
            "channels": [self._one(name) for name in sorted(self._channels)],
            "inbound": {"accepted": self._accepted, "duplicate": self._duplicate},
            # 自定义 DedupeStore 未必有 size（协议只要求 mark），所以只对内置实现报
            "dedupe_size": (
                self._dedupe.size() if isinstance(self._dedupe, InMemoryDedupe) else None
            ),
        }

    def _one(self, name: str) -> dict[str, Any]:
        return {
            "name": name,
            "sent": self._sent.get(name, 0),
            "failed": self._failed.get(name, 0),
            "rejected": self._rejected.get(name, 0),
            "circuit": self._circuit.state(name),
            "failures": self._circuit.failures(name),
        }
