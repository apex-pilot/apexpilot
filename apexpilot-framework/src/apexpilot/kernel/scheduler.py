"""定时任务内核：什么时候触发、错过怎么办、由谁驱动。

只做三件事，其余一概不做（持久化、重试、分布式选主都在别处）：

1. **算准下一次** —— ``Interval`` / ``At`` / ``Cron`` 三种表达式统一成 ``next_after``
2. **如实执行** —— 到点就跑，失败只记录不外抛，一个任务炸了不能拖垮整张表
3. **说清错过** —— 停机期间漏掉的时刻按策略处理，不让它悄悄消失

驱动方式由宿主决定：直接调 :meth:`Scheduler.tick`（CLI / Lambda / 测试），
或 :meth:`Scheduler.start` 起一个守护线程。**import 本模块不产生任何线程**。
"""

from __future__ import annotations

import logging
import random
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Callable

from .errors import CronError, DuplicateJobError, ScheduleError

__all__ = (
    "Scheduler",
    "Job",
    "RunRecord",
    "Interval",
    "At",
    "Cron",
    "MisfirePolicy",
    "Schedule",
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.isoformat()


# ---------------------------------------------------------------------- 触发表达式
class Interval:
    """固定间隔。

    ``jitter`` 是上限（秒），每次计算时在 ``[0, jitter]`` 里取随机值加上去——
    集群里同一时刻启动的一批实例如果间隔完全相同，会一直同时打同一个库。
    """

    __slots__ = ("seconds", "jitter")

    def __init__(self, seconds: float, jitter: float = 0.0) -> None:
        if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or seconds <= 0:
            raise ScheduleError(f"seconds 必须是正数，当前为 {seconds!r}")
        if not isinstance(jitter, (int, float)) or isinstance(jitter, bool) or jitter < 0:
            raise ScheduleError(f"jitter 必须是非负数，当前为 {jitter!r}")
        self.seconds = float(seconds)
        self.jitter = float(jitter)

    def next_after(self, moment: datetime) -> datetime:
        delay = self.seconds
        if self.jitter:
            delay += random.uniform(0.0, self.jitter)
        return moment + timedelta(seconds=delay)

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, Interval)
            and other.seconds == self.seconds
            and other.jitter == self.jitter
        )

    def __hash__(self) -> int:
        return hash(("interval", self.seconds, self.jitter))

    def __repr__(self) -> str:
        return f"Interval(seconds={self.seconds!r}, jitter={self.jitter!r})"


class At:
    """一次性触发。到点后 ``next_after`` 返回 ``None``，表示不再触发。"""

    __slots__ = ("when",)

    def __init__(self, when: datetime) -> None:
        if not isinstance(when, datetime):
            raise ScheduleError(f"when 必须是 datetime，当前为 {type(when).__name__}")
        if when.tzinfo is None:
            raise ScheduleError("when 必须带时区——无时区的时间在跨机器时语义不稳定")
        self.when = when

    def next_after(self, moment: datetime) -> datetime | None:
        return self.when if self.when > moment else None

    def __eq__(self, other: object) -> bool:
        return isinstance(other, At) and other.when == self.when

    def __hash__(self) -> int:
        return hash(("at", self.when))

    def __repr__(self) -> str:
        return f"At(when={self.when.isoformat()!r})"


#: cron 五个字段：名字、下界、上界
_CRON_FIELDS = (
    ("分钟", 0, 59),
    ("小时", 0, 23),
    ("日", 1, 31),
    ("月", 1, 12),
    # 周：POSIX 允许 0-7，7 与 0 都表示周日（很多现成表达式就写 7）
    ("周", 0, 7),
)


def _parse_field(text: str, low: int, high: int, name: str) -> frozenset[int]:
    """解析一个 cron 字段成取值集合。

    支持 ``*`` / ``n`` / ``a-b`` / ``*/n`` / ``a-b/n`` / ``a,b`` 及其组合。
    ``a/n`` 按「从 a 到上界、步长 n」解释（Vixie cron 的行为），因为把 ``5/10``
    理解成「只有 5」几乎没有实用价值。
    """
    values: set[int] = set()
    for raw in text.split(","):
        part = raw.strip()
        if not part:
            raise CronError(f"{name}字段含空项：{text!r}")

        step = 1
        base = part
        if "/" in part:
            base, _, step_text = part.partition("/")
            if not step_text.strip().isdigit():
                raise CronError(f"{name}字段步长不是正整数：{part!r}")
            step = int(step_text)
            if step < 1:
                raise CronError(f"{name}字段步长必须 >= 1：{part!r}")

        if base.strip() == "*":
            start, end = low, high
        elif "-" in base:
            left, _, right = base.partition("-")
            if not (left.strip().isdigit() and right.strip().isdigit()):
                raise CronError(f"{name}字段区间写法非法：{part!r}")
            start, end = int(left), int(right)
        else:
            if not base.strip().isdigit():
                raise CronError(f"{name}字段含非数字项：{part!r}")
            start = int(base)
            # 带步长的单值（如 5/10）从该值一直走到上界
            end = high if step > 1 else start

        if not (low <= start <= high and low <= end <= high):
            raise CronError(f"{name}字段超出范围 {low}-{high}：{part!r}")
        if start > end:
            raise CronError(f"{name}字段区间起点大于终点：{part!r}")
        values.update(range(start, end + 1, step))

    if not values:
        raise CronError(f"{name}字段没有任何取值：{text!r}")
    return frozenset(values)


@dataclass(frozen=True)
class Cron:
    """五字段 cron 表达式（分 时 日 月 周）。

    日与周同时受限时取**或**——POSIX cron 的语义。改成交集虽然"更符合直觉"，
    但会让照标准写下 ``0 0 1 * 1`` 的人得到完全不同的行为。
    """

    expr: str
    _minutes: frozenset[int] = field(default=frozenset(), init=False, repr=False, compare=False)
    _hours: frozenset[int] = field(default=frozenset(), init=False, repr=False, compare=False)
    _days: frozenset[int] = field(default=frozenset(), init=False, repr=False, compare=False)
    _months: frozenset[int] = field(default=frozenset(), init=False, repr=False, compare=False)
    _weekdays: frozenset[int] = field(default=frozenset(), init=False, repr=False, compare=False)
    _day_restricted: bool = field(default=False, init=False, repr=False, compare=False)
    _weekday_restricted: bool = field(default=False, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.expr, str) or not self.expr.strip():
            raise CronError(f"cron 表达式不能为空：{self.expr!r}")
        parts = self.expr.split()
        if len(parts) != 5:
            raise CronError(
                f"cron 表达式必须是 5 个字段（分 时 日 月 周），当前 {len(parts)} 个：{self.expr!r}"
            )
        parsed = [
            _parse_field(text, low, high, name)
            for (name, low, high), text in zip(_CRON_FIELDS, parts)
        ]
        for index, name in enumerate(("_minutes", "_hours", "_days", "_months")):
            object.__setattr__(self, name, parsed[index])
        # 7 与 0 都是周日：不归一的话 ``* * * * 7`` 永远匹配不上
        object.__setattr__(
            self, "_weekdays", frozenset(0 if value == 7 else value for value in parsed[4])
        )
        object.__setattr__(self, "_day_restricted", parts[2].strip() != "*")
        object.__setattr__(self, "_weekday_restricted", parts[4].strip() != "*")

    def _day_matches(self, moment: datetime) -> bool:
        day_ok = moment.day in self._days
        # Python: 周一=0；cron: 周日=0
        cron_weekday = (moment.weekday() + 1) % 7
        weekday_ok = cron_weekday in self._weekdays
        if self._day_restricted and self._weekday_restricted:
            return day_ok or weekday_ok
        return day_ok and weekday_ok

    def matches(self, moment: datetime) -> bool:
        """判断 ``moment``（精确到分钟）是否命中本表达式。

        ``next_after`` 内部就在判「这一刻是否命中」；单独暴露出来是因为调度器最常问的是
        「现在该不该触发」——用 ``next_after`` 反推要多算一步，还得把「秒与微秒要归零」
        这条隐含规则复制到调用方，而漏了它就会一直是 False。
        """
        return (
            moment.minute in self._minutes
            and moment.hour in self._hours
            and moment.month in self._months
            and self._day_matches(moment)
        )


    def next_after(self, moment: datetime) -> datetime | None:
        """下一个匹配时刻（严格晚于 ``moment``，秒与微秒归零）。

        逐层跳跃（月 → 日 → 时 → 分）而不是逐分钟暴力试探：后者在
        ``0 0 1 1 *``（每年元旦）这种表达式上要跑五十多万次。
        """
        candidate = moment.replace(second=0, microsecond=0) + timedelta(minutes=1)
        # 上限按四年算，足以覆盖闰年与所有合法表达式
        for _ in range(4 * 366):
            if candidate.month not in self._months:
                year = candidate.year + (1 if candidate.month == 12 else 0)
                month = 1 if candidate.month == 12 else candidate.month + 1
                candidate = candidate.replace(
                    year=year, month=month, day=1, hour=0, minute=0
                )
                continue

            if not self._day_matches(candidate):
                candidate = (candidate + timedelta(days=1)).replace(hour=0, minute=0)
                continue

            if candidate.hour not in self._hours:
                candidate = (candidate + timedelta(hours=1)).replace(minute=0)
                continue

            # 分钟只在**当前这一小时内**找：一旦跨到下一小时，hour 可能已经不再匹配
            # （``0 10 * * *`` 在 10:00 之后应当是次日 10:00，不能返回 11:00），
            # 所以跨小时就 break 回外层，由外层重新校验月 / 日 / 时。
            start_hour = candidate.hour
            for _minute in range(60):
                if candidate.hour != start_hour:
                    break
                if candidate.minute in self._minutes:
                    return candidate
                candidate += timedelta(minutes=1)
        return None

    def __repr__(self) -> str:
        return f"Cron({self.expr!r})"


#: 三种表达式的联合类型
Schedule = Interval | At | Cron


class MisfirePolicy(str, Enum):
    """进程停机期间错过的时刻怎么处理。

    只有两档，因为真正有区别的只有两档：**补或不补**。

    曾经设计过第三档 ``ONCE``（"补一次但保持相位"），实现后发现在严格推进的
    表达式上它算出的下次时刻与 ``SKIP`` 完全相同——两个名字一样的行为比少一档
    更伤人。要补就全补（``ALL``），不补就只跑当前这次（``SKIP``）。
    """

    SKIP = "skip"
    """只跑当前这一次，历史上错过的丢掉，下一次从现在起算。默认。"""

    ALL = "all"
    """把错过的时刻逐个补完。慎用：停机一小时 × 每分钟 = 60 次涌入。"""


# -------------------------------------------------------------------------- 任务
@dataclass(frozen=True)
class Job:
    """一条定时任务定义。"""

    job_id: str
    schedule: Schedule
    handler: Callable[[], Any]
    misfire: MisfirePolicy = MisfirePolicy.SKIP
    max_runs: int | None = None
    enabled: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.job_id, str) or not self.job_id.strip():
            raise ScheduleError(f"job_id 必须是非空字符串，当前为 {self.job_id!r}")
        if not callable(self.handler):
            raise ScheduleError(f"handler 必须可调用，当前为 {type(self.handler).__name__}")
        if not isinstance(self.schedule, (Interval, At, Cron)):
            raise ScheduleError(
                f"schedule 必须是 Interval/At/Cron，当前为 {type(self.schedule).__name__}"
            )
        if not isinstance(self.misfire, MisfirePolicy):
            object.__setattr__(self, "misfire", MisfirePolicy(self.misfire))
        if self.max_runs is not None and (
            not isinstance(self.max_runs, int)
            or isinstance(self.max_runs, bool)
            or self.max_runs < 1
        ):
            raise ScheduleError(f"max_runs 必须是正整数或 None，当前为 {self.max_runs!r}")


@dataclass(frozen=True)
class RunRecord:
    """一次触发的如实记录。失败不抛异常，记在这里。"""

    job_id: str
    scheduled_at: str
    started_at: str
    ok: bool
    error: str | None = None
    skipped: bool = False
    """上一次还没跑完，本次跳过。"""


@dataclass
class _Entry:
    job: Job
    next_run: datetime | None
    runs: int = 0
    running: bool = False


# ------------------------------------------------------------------------ 调度器
class Scheduler:
    """一个调度器实例管一组任务。

    实例归属调用方（在 SDK 里是 ``AppContext``，即一个 app 一个实例）——
    不共享，A 的任务不会被 B 触发。
    """

    def __init__(self, *, clock: Callable[[], datetime] | None = None) -> None:
        self._lock = threading.RLock()
        self._entries: dict[str, _Entry] = {}
        self._clock = clock or _utc_now
        self._thread: threading.Thread | None = None
        self._stop_flag = threading.Event()

    # ---------------------------------------------------------------- 增删查
    def add(self, job: Job) -> Job:
        """加入一个任务。重复 ``job_id`` 抛 :class:`DuplicateJobError`。"""
        with self._lock:
            if job.job_id in self._entries:
                raise DuplicateJobError(f"任务 {job.job_id!r} 已存在")
            now = self._clock()
            # 一次性任务若已过期，next_run 直接是 None：注册即不触发
            next_run = job.schedule.next_after(now) if job.enabled else None
            self._entries[job.job_id] = _Entry(job=job, next_run=next_run)
            return job

    def remove(self, job_id: str) -> bool:
        with self._lock:
            return self._entries.pop(job_id, None) is not None

    def get(self, job_id: str) -> Job:
        with self._lock:
            entry = self._entries.get(job_id)
            if entry is None:
                raise ScheduleError(f"任务 {job_id!r} 不存在")
            return entry.job

    def jobs(self) -> tuple[Job, ...]:
        with self._lock:
            return tuple(entry.job for entry in self._entries.values())

    def next_run_of(self, job_id: str) -> datetime | None:
        with self._lock:
            entry = self._entries.get(job_id)
            if entry is None:
                raise ScheduleError(f"任务 {job_id!r} 不存在")
            return entry.next_run

    def runs_of(self, job_id: str) -> int:
        with self._lock:
            entry = self._entries.get(job_id)
            if entry is None:
                raise ScheduleError(f"任务 {job_id!r} 不存在")
            return entry.runs

    def next_due(self, moment: datetime | None = None) -> Job | None:
        """最近一个待触发的任务；没有则 ``None``。只读，不触发。"""
        now = moment or self._clock()
        with self._lock:
            candidates = [
                (entry.next_run, entry.job)
                for entry in self._entries.values()
                if entry.job.enabled and entry.next_run is not None and entry.next_run > now
            ]
        if not candidates:
            return None
        return min(candidates, key=lambda item: item[0])[1]

    # ---------------------------------------------------------------- 暂停恢复
    def pause(self, job_id: str) -> None:
        self._set_enabled(job_id, False)

    def resume(self, job_id: str) -> None:
        self._set_enabled(job_id, True)

    def _set_enabled(self, job_id: str, enabled: bool) -> None:
        with self._lock:
            entry = self._entries.get(job_id)
            if entry is None:
                raise ScheduleError(f"任务 {job_id!r} 不存在")
            entry.job = replace(entry.job, enabled=enabled)
            if enabled and entry.next_run is None:
                entry.next_run = entry.job.schedule.next_after(self._clock())
            elif not enabled:
                entry.next_run = None

    # ---------------------------------------------------------------- 执行
    def tick(self, moment: datetime | None = None) -> tuple[RunRecord, ...]:
        """把所有到期的任务各执行一次，返回本次的 run 记录。

        **每个任务在一次 tick 里最多跑一次**（``misfire=ALL`` 除外）——
        否则停机一夜后一次 tick 就会把积压全部灌进来。
        """
        now = moment or self._clock()
        records: list[RunRecord] = []
        ready: list[tuple[_Entry, list[datetime], datetime | None]] = []

        with self._lock:
            for entry in self._entries.values():
                if not entry.job.enabled or entry.next_run is None:
                    continue
                if entry.next_run > now:
                    continue
                if entry.running:
                    # 上一次还在跑：跳过并如实记录，绝不并发跑同一个任务
                    records.append(
                        RunRecord(
                            job_id=entry.job.job_id,
                            scheduled_at=_iso(entry.next_run),
                            started_at=_iso(now),
                            ok=False,
                            error="上一次执行尚未结束",
                            skipped=True,
                        )
                    )
                    continue
                points, future = self._missed_points(entry.job.schedule, entry.next_run, now)
                if not points:
                    entry.next_run = future
                    continue
                entry.running = True
                ready.append((entry, points, future))

        for entry, points, future in ready:
            records.extend(self._execute(entry, points, future, now))
        return tuple(records)

    def _execute(
        self,
        entry: _Entry,
        points: list[datetime],
        future: datetime | None,
        now: datetime,
    ) -> list[RunRecord]:
        """真正调用 handler。异常一律转成记录，不外抛。"""
        repeats = len(points) if entry.job.misfire is MisfirePolicy.ALL else 1
        records: list[RunRecord] = []

        for index in range(repeats):
            scheduled = points[index]
            started = self._clock()
            try:
                entry.job.handler()
                ok, error = True, None
            except Exception as exc:  # noqa: BLE001 - 单个任务失败不得影响整张表
                ok = False
                error = f"{type(exc).__name__}: {exc}"
                logging.getLogger(__name__).warning(
                    "定时任务 %s 执行失败", entry.job.job_id, exc_info=True
                )
            records.append(
                RunRecord(
                    job_id=entry.job.job_id,
                    scheduled_at=_iso(scheduled),
                    started_at=_iso(started),
                    ok=ok,
                    error=error,
                )
            )

        with self._lock:
            entry.runs += repeats
            entry.running = False
            if entry.job.max_runs is not None and entry.runs >= entry.job.max_runs:
                entry.job = replace(entry.job, enabled=False)
                entry.next_run = None
            elif entry.job.misfire is MisfirePolicy.SKIP:
                # 相位重置：从现在算下一次，把积压直接丢掉
                entry.next_run = entry.job.schedule.next_after(now)
            else:
                # 相位保持：错过的时刻之外，下一个原定时刻照旧
                entry.next_run = future
        return records

    @staticmethod
    def _missed_points(
        schedule: Schedule, start: datetime, now: datetime, limit: int = 1000
    ) -> tuple[list[datetime], datetime | None]:
        """``start``（含）到 ``now``（含）之间的全部触发时刻，附带其后第一个时刻。"""
        points: list[datetime] = []
        cursor: datetime | None = start
        while cursor is not None and cursor <= now and len(points) < limit:
            points.append(cursor)
            following = schedule.next_after(cursor)
            if following is not None and following <= cursor:
                # 表达式没有推进时间，宁可停下也不死循环
                logging.getLogger(__name__).warning("调度表达式未推进时间：%r", schedule)
                return points, None
            cursor = following
        return points, cursor

    # ---------------------------------------------------------------- 后台驱动
    @property
    def is_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self, interval: float = 0.5) -> None:
        """起一个守护线程，每 ``interval`` 秒调一次 :meth:`tick`。

        重复调用不会创建第二个线程。**只有显式调用这里才会起线程**——
        import 本模块不会。
        """
        if not isinstance(interval, (int, float)) or isinstance(interval, bool) or interval <= 0:
            raise ScheduleError(f"interval 必须是正数，当前为 {interval!r}")
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_flag.clear()
            self._thread = threading.Thread(
                target=self._loop,
                args=(float(interval),),
                name=f"apexpilot-scheduler-{id(self):x}",
                daemon=True,
            )
            self._thread.start()

    def _loop(self, interval: float) -> None:
        while not self._stop_flag.wait(interval):
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - 循环不能因为一次 tick 崩掉
                logging.getLogger(__name__).warning("调度循环异常", exc_info=True)

    def stop(self, timeout: float | None = 5.0) -> None:
        """停止后台线程。**幂等**，未启动时调用也不报错。"""
        self._stop_flag.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)
        self._thread = None

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
