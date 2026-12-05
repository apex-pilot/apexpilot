"""任务定义与它的可持久化形态。

关键约束：**处理器不能直接存**。`Job.handler` 是函数对象，序列化不了，所以持久化
形态只存一个名字（``handler_ref``），恢复时去注册表里找回来。

找不到就不恢复——宁可让使用者看到「这个任务没能恢复，因为处理器不存在」，
也不要拿个哑函数顶上。一个静默不干活的定时任务比一个报错的任务危险得多。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from apexpilot.kernel import At, Cron, Interval, MisfirePolicy, ScheduleError

__all__ = (
    "JobSpec",
    "JobView",
    "RestoreReport",
    "format_schedule",
    "parse_schedule",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _require_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ScheduleError(f"{name} 必须是非空字符串，当前为 {value!r}")
    return value.strip()


def format_schedule(schedule: Interval | At | Cron) -> str:
    """把表达式写成可存进数据库列的字符串。

    ``Interval.jitter`` 不参与序列化：它是运行期的打散策略（防集群同时打库），
    不是任务定义的一部分——存下来会让「配置」与「运行行为」混在一起。
    """
    if isinstance(schedule, Interval):
        seconds = schedule.seconds
        text = str(int(seconds)) if float(seconds).is_integer() else str(seconds)
        return f"interval:{text}"
    if isinstance(schedule, At):
        return f"at:{schedule.when.isoformat()}"
    if isinstance(schedule, Cron):
        return f"cron:{schedule.expr}"
    raise ScheduleError(
        f"schedule 必须是 Interval/At/Cron，当前为 {type(schedule).__name__}"
    )


def parse_schedule(text: str) -> Interval | At | Cron:
    """把字符串还原成表达式。解析失败抛 :class:`ScheduleError`／``CronError``。

    不猜、不降级：写错了就在加载期报出来，而不是悄悄当成「每分钟跑一次」。
    """
    raw = _require_text(text, "schedule")
    kind, sep, rest = raw.partition(":")
    if not sep:
        raise ScheduleError(
            f"schedule 必须形如 'interval:60' / 'at:<ISO时间>' / 'cron:<五字段>'，当前为 {raw!r}"
        )
    kind = kind.strip().lower()
    rest = rest.strip()

    if kind == "interval":
        try:
            return Interval(float(rest))
        except ValueError as exc:
            raise ScheduleError(f"interval 的秒数不是数字：{rest!r}") from exc
        except ScheduleError:
            raise
    if kind == "at":
        try:
            return At(datetime.fromisoformat(rest))
        except ValueError as exc:
            raise ScheduleError(f"at 的时间不是合法 ISO8601：{rest!r}") from exc
    if kind == "cron":
        return Cron(rest)
    raise ScheduleError(f"未知的 schedule 类型 {kind!r}（只支持 interval / at / cron）")


@dataclass(frozen=True)
class JobSpec:
    """一条可持久化的任务定义。"""

    job_id: str
    schedule: str
    handler_ref: str
    misfire: str = MisfirePolicy.SKIP.value
    max_runs: int | None = None
    enabled: bool = True
    created_at: str = field(default_factory=_utc_now)

    def __post_init__(self) -> None:
        object.__setattr__(self, "job_id", _require_text(self.job_id, "job_id"))
        object.__setattr__(self, "schedule", _require_text(self.schedule, "schedule"))
        object.__setattr__(self, "handler_ref", _require_text(self.handler_ref, "handler_ref"))

        # 构造期就把表达式解一遍：写错的配置不该等到第一次 tick 才暴露
        parse_schedule(self.schedule)

        try:
            policy = MisfirePolicy(self.misfire)
        except ValueError as exc:
            raise ScheduleError(
                f"misfire 只能是 {[item.value for item in MisfirePolicy]}，当前为 {self.misfire!r}"
            ) from exc
        object.__setattr__(self, "misfire", policy.value)

        if self.max_runs is not None and (
            not isinstance(self.max_runs, int)
            or isinstance(self.max_runs, bool)
            or self.max_runs < 1
        ):
            raise ScheduleError(f"max_runs 必须是正整数或 None，当前为 {self.max_runs!r}")

    @property
    def misfire_policy(self) -> MisfirePolicy:
        return MisfirePolicy(self.misfire)


@dataclass(frozen=True)
class JobView:
    """管理面看到的一条任务：定义 + 运行态。"""

    spec: JobSpec
    next_run: datetime | None = None
    runs: int = 0
    scheduled: bool = False
    """是否已装进调度器。``False`` 通常意味着处理器没注册或任务已暂停。"""

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.spec.job_id,
            "schedule": self.spec.schedule,
            "handler_ref": self.spec.handler_ref,
            "misfire": self.spec.misfire,
            "enabled": self.spec.enabled,
            "next_run": self.next_run.isoformat() if self.next_run else None,
            "runs": self.runs,
            "scheduled": self.scheduled,
        }


@dataclass(frozen=True)
class RestoreReport:
    """恢复结果。``skipped`` 是 ``(job_id, 原因)``，不是静默失败。"""

    restored: tuple[str, ...] = ()
    skipped: tuple[tuple[str, str], ...] = ()

    @property
    def ok(self) -> bool:
        return not self.skipped
