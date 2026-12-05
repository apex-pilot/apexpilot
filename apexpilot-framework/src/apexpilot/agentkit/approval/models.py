"""审批的策略与记录模型。

三组概念要分清，混在一起会让后续每处判断都含糊：

- **策略**（:class:`ApprovalPolicy`）：怎么做决定——等谁、等几个、超时怎么办
- **票**（:class:`ApprovalDecision`）：某人某时投了什么，是不可变的事实
- **请求**（:class:`ApprovalRequest`）：策略挂在某个 ``approval_id`` 上，带截止时间

``PendingInterrupt`` 只记状态，不记策略——状态机不该关心业务配置。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum

from ..checkpoint import utc_now

__all__ = (
    "ApprovalMode",
    "TimeoutAction",
    "RejectAction",
    "Decision",
    "ApprovalPolicy",
    "ApprovalDecision",
    "ApprovalRequest",
)


class ApprovalMode(str, Enum):
    """几个人同意才算通过。"""

    ANY = "any"
    """任一可审批人批准即通过。"""

    ALL = "all"
    """全部可审批人都批准（会签）。要求 ``assignees`` 非空。"""

    QUORUM = "quorum"
    """批准票数达到 ``required`` 即通过。"""


class TimeoutAction(str, Enum):
    """超时未处理怎么办。"""

    APPROVE = "approve"
    REJECT = "reject"
    EXPIRE = "expire"
    """只标记过期，不替人做决定——默认值。"""


class RejectAction(str, Enum):
    """被驳回后执行往哪走。"""

    ABORT = "abort"
    RETRY = "retry"


class Decision(str, Enum):
    """单张票的态度。"""

    APPROVE = "approve"
    REJECT = "reject"


def _ensure_tuple(value: object, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        raise TypeError(f"{name} 必须是字符串序列，不能直接给字符串（会把每个字符拆开）")
    items = tuple(value)  # type: ignore[arg-type]
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{name} 的每一项都必须是非空字符串，当前含 {item!r}")
    return tuple(item.strip() for item in items)


@dataclass(frozen=True)
class ApprovalPolicy:
    """审批策略。

    ``assignees`` 为空表示不限定身份（任何调用方都可批），与 ``ANY`` 搭配是
    「一个人点头就行、但先得挂着策略」的最省事配置。``ALL`` 模式下不允许为空——
    空集合的「全部同意」在数学上恒真，会变成自动放行。
    """

    assignees: tuple[str, ...] = ()
    mode: ApprovalMode = ApprovalMode.ANY
    required: int | None = None
    timeout_seconds: float | None = None
    on_timeout: TimeoutAction = TimeoutAction.EXPIRE
    on_reject: RejectAction = RejectAction.ABORT

    def __post_init__(self) -> None:
        object.__setattr__(self, "assignees", _ensure_tuple(self.assignees, "assignees"))
        if not isinstance(self.mode, ApprovalMode):
            object.__setattr__(self, "mode", ApprovalMode(self.mode))
        if not isinstance(self.on_timeout, TimeoutAction):
            object.__setattr__(self, "on_timeout", TimeoutAction(self.on_timeout))
        if not isinstance(self.on_reject, RejectAction):
            object.__setattr__(self, "on_reject", RejectAction(self.on_reject))

        if self.timeout_seconds is not None and (
            not isinstance(self.timeout_seconds, (int, float))
            or isinstance(self.timeout_seconds, bool)
            or self.timeout_seconds <= 0
        ):
            raise ValueError(f"timeout_seconds 必须是正数或 None，当前为 {self.timeout_seconds!r}")

        if self.mode is ApprovalMode.ALL and not self.assignees:
            raise ValueError("ALL（会签）模式必须给出 assignees——空集合的「全部同意」恒真")

        if self.mode is ApprovalMode.QUORUM:
            if self.required is None:
                raise ValueError("QUORUM 模式必须给出 required（需要的批准票数）")
            if (
                not isinstance(self.required, int)
                or isinstance(self.required, bool)
                or self.required < 1
            ):
                raise ValueError(f"required 必须是正整数，当前为 {self.required!r}")
            if self.assignees and self.required > len(self.assignees):
                raise ValueError(
                    f"required={self.required} 超过可审批人数 {len(self.assignees)}，永远凑不齐"
                )
        elif self.required is not None:
            raise ValueError(f"required 只在 QUORUM 模式下有意义，当前 mode={self.mode.value}")


@dataclass(frozen=True)
class ApprovalDecision:
    """一张票。不可变——它是审计事实，不是可变状态。"""

    approval_id: str
    approver: str
    decision: Decision
    reason: str = ""
    at: str = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        for name in ("approval_id", "approver"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} 必须是非空字符串，当前为 {value!r}")
            object.__setattr__(self, name, value.strip())
        if not isinstance(self.decision, Decision):
            object.__setattr__(self, "decision", Decision(self.decision))


@dataclass(frozen=True)
class ApprovalRequest:
    """策略挂在某个审批上，带绝对截止时间。"""

    approval_id: str
    policy: ApprovalPolicy
    deadline: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.approval_id, str) or not self.approval_id.strip():
            raise ValueError(f"approval_id 必须是非空字符串，当前为 {self.approval_id!r}")
        if not isinstance(self.policy, ApprovalPolicy):
            raise TypeError("policy 必须是 ApprovalPolicy")

    @classmethod
    def create(
        cls,
        approval_id: str,
        policy: ApprovalPolicy,
        *,
        now: datetime | None = None,
    ) -> ApprovalRequest:
        """按 ``policy.timeout_seconds`` 换算出绝对 ``deadline``。

        存绝对时间而不是相对秒数：审批可能在几小时后才被读，那时「还剩多少秒」
        已经没有意义，只有截止时刻是可比较的。
        """
        deadline: str | None = None
        if policy.timeout_seconds is not None:
            base = now or datetime.now(timezone.utc)
            deadline = (base + timedelta(seconds=policy.timeout_seconds)).isoformat()
        return cls(approval_id=approval_id.strip(), policy=policy, deadline=deadline)


def is_expired(deadline: str | None, *, now: datetime | None = None) -> bool:
    """``deadline`` 是否已过。无截止时间视为永不过期。"""
    if deadline is None:
        return False
    moment = now or datetime.now(timezone.utc)
    target = datetime.fromisoformat(deadline)
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    return moment >= target
