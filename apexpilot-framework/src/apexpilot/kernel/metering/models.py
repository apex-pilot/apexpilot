"""计量的数据结构：事件、汇总、配额、聚合项。

放 kernel 的约束是零第三方依赖 + 可独立嵌入，所以这里只有 dataclass 与校验，
不碰存储、不碰时钟、不碰日志。

**事件与汇总是两种东西**：``UsageEvent`` 是一条不可变事实（审计要看原始记录），
``UsageTotal`` 是可加的聚合（配额判定看它）。混成一个类型的话，要么审计丢细节，
要么配额判定得每次遍历全部历史。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Mapping

__all__ = (
    "MeterEntry",
    "Quota",
    "UsageEvent",
    "UsageTotal",
    "utc_now",
)


def utc_now() -> str:
    """ISO 8601 UTC 时间，秒级精度。**带时区**：不带的话跨时区汇总会错。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class UsageEvent:
    """一次用量事实。不可变——它是审计依据，不是可变状态。"""

    kind: str
    """类别，如 ``llm`` / ``tool`` / ``node``。不限定取值，宿主可自定义。"""

    name: str
    """具体名称：模型名、工具 id、节点名。"""

    input_tokens: int = 0
    output_tokens: int = 0
    calls: int = 1
    """调用次数。1 条事件也可能是多次调用（如批量重试）。"""

    duration: float = 0.0
    """耗时（秒）。"""

    ok: bool = True
    app_id: str = ""
    tenant: str = ""
    user: str = ""
    at: str = field(default_factory=utc_now)
    labels: Mapping[str, str] = field(default_factory=dict)
    """自由标签。**不参与聚合键**：它只是附带的筛选信息，不是区分主体的维度。"""

    def __post_init__(self) -> None:
        for name in ("kind", "name"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} 必须是非空字符串，当前为 {value!r}")
            object.__setattr__(self, name, value.strip())

        for name in ("input_tokens", "output_tokens", "calls"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool):
                raise ValueError(f"{name} 必须是整数，当前为 {value!r}")
            if value < 0:
                raise ValueError(f"{name} 不能为负，当前为 {value}")

        if not isinstance(self.duration, (int, float)) or isinstance(self.duration, bool):
            raise ValueError(f"duration 必须是数字，当前为 {self.duration!r}")
        if self.duration < 0:
            raise ValueError(f"duration 不能为负，当前为 {self.duration}")

        # 冻结一份副本：外部的 dict 在事件创建后被改，会让审计事实与当时不符
        object.__setattr__(self, "labels", MappingProxyType(dict(self.labels)))

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def key(self) -> tuple[str, str, str, str, str]:
        """聚合键：类别 + 名称 + 三个租户维度。"""
        return (self.kind, self.name, self.app_id, self.tenant, self.user)

    def as_total(self) -> UsageTotal:
        return UsageTotal(
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            calls=self.calls,
            duration=float(self.duration),
            failures=0 if self.ok else self.calls,
        )


@dataclass(frozen=True)
class UsageTotal:
    """可加的汇总值。聚合查询与配额判定都用它。"""

    input_tokens: int = 0
    output_tokens: int = 0
    calls: int = 0
    duration: float = 0.0
    failures: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def succeeded(self) -> int:
        return self.calls - self.failures

    def __add__(self, other: UsageTotal) -> UsageTotal:
        if not isinstance(other, UsageTotal):
            return NotImplemented
        return UsageTotal(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            calls=self.calls + other.calls,
            duration=self.duration + other.duration,
            failures=self.failures + other.failures,
        )

    def is_zero(self) -> bool:
        return (
            self.input_tokens == 0
            and self.output_tokens == 0
            and self.calls == 0
            and self.duration == 0.0
            and self.failures == 0
        )


@dataclass(frozen=True)
class Quota:
    """用量上限。未设置的项表示不限。"""

    max_tokens: int | None = None
    max_calls: int | None = None
    max_duration: float | None = None

    def __post_init__(self) -> None:
        for name, value in (
            ("max_tokens", self.max_tokens),
            ("max_calls", self.max_calls),
            ("max_duration", self.max_duration),
        ):
            if value is not None and value < 0:
                raise ValueError(f"{name} 不能为负，当前为 {value!r}")
        if self.max_tokens is None and self.max_calls is None and self.max_duration is None:
            raise ValueError(
                "Quota 三项全为 None 等于不限额，没有意义——不限额就不该传入 Quota"
            )

    def exceeded_by(self, total: UsageTotal) -> str | None:
        """超限时返回原因，未超返回 ``None``。

        注意判定用的是 **``>`` 而非 ``>=``**：正好用满不算超，这是配额语义的常识。
        """
        if self.max_tokens is not None and total.total_tokens > self.max_tokens:
            return f"token 用量 {total.total_tokens} 超过上限 {self.max_tokens}"
        if self.max_calls is not None and total.calls > self.max_calls:
            return f"调用次数 {total.calls} 超过上限 {self.max_calls}"
        if self.max_duration is not None and total.duration > self.max_duration:
            return f"累计耗时 {total.duration:.3f}s 超过上限 {self.max_duration}s"
        return None

    def would_exceed(
        self,
        total: UsageTotal,
        *,
        tokens: int = 0,
        calls: int = 0,
        duration: float = 0.0,
    ) -> str | None:
        """预检：当前用量 + 即将发生的一次，会不会超。

        调用前预判的价值：LLM 场景下事后才发现超限，钱已经花出去了。
        """
        projected = UsageTotal(
            input_tokens=total.input_tokens + tokens,
            output_tokens=total.output_tokens,
            calls=total.calls + calls,
            duration=total.duration + duration,
            failures=total.failures,
        )
        return self.exceeded_by(projected)


@dataclass(frozen=True)
class MeterEntry:
    """一个聚合键下的汇总，用于生成报表。"""

    kind: str
    name: str
    app_id: str
    tenant: str
    user: str
    total: UsageTotal
