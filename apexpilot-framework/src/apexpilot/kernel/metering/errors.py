"""计量的错误。

统一继承 ``ApexPilotError``：宿主可能把内核异常映射成一个响应体，
混着裸 ``Exception`` 会让这种映射漏掉一半。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..errors import ApexPilotError

if TYPE_CHECKING:  # 仅用于标注，避免运行时循环依赖
    from .models import Quota, UsageTotal

__all__ = ("MeteringError", "QuotaExceededError")


class MeteringError(ApexPilotError, ValueError):
    """计量层的参数错误（事件不合法、汇总维度写错等）。"""


class QuotaExceededError(MeteringError):
    """用量已超配额。

    带上配额与当前的用量：只报「超额」的话，运维还得自己再查一遍才能
    知道超了多少、差多少。
    """

    def __init__(self, reason: str, *, quota: Quota, total: UsageTotal) -> None:
        super().__init__(reason)
        self.reason = reason
        self.quota = quota
        self.total = total

    def __str__(self) -> str:
        return self.reason

    def as_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "quota": {
                "max_tokens": self.quota.max_tokens,
                "max_calls": self.quota.max_calls,
                "max_duration": self.quota.max_duration,
            },
            "total": {
                "input_tokens": self.total.input_tokens,
                "output_tokens": self.total.output_tokens,
                "total_tokens": self.total.total_tokens,
                "calls": self.total.calls,
                "duration": self.total.duration,
                "failures": self.total.failures,
            },
        }
