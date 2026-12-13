"""定时任务内核：算准时间、如实执行、说清错过。

时间相关的测试全部通过注入 ``clock`` 或显式传 ``moment`` 控制，**不 sleep**——
靠 sleep 的测试在 CI 上迟早会随机失败，而且掩盖不了真正的逻辑错误。
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest

from apexpilot.kernel import (
    At,
    Cron,
    CronError,
    DuplicateJobError,
    Interval,
    Job,
    MisfirePolicy,
    ScheduleError,
    Scheduler,
)

BASE = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def make_scheduler():  # noqa: ANN201 - 测试辅助
    """可变时钟：测试自己推时间，不依赖真实流逝。"""
    now = [BASE]
    scheduler = Scheduler(clock=lambda: now[0])
    return scheduler, now


# ------------------------------------------------------------------ 触发表达式
def test_interval_adds_seconds() -> None:
    assert Interval(60).next_after(BASE) == BASE + timedelta(seconds=60)


def test_interval_rejects_non_positive() -> None:
    with pytest.raises(ScheduleError, match="正数"):
        Interval(0)


def test_at_fires_once_then_stops() -> None:
    target = BASE + timedelta(hours=1)
    assert At(target).next_after(BASE) == target
    assert At(target).next_after(target) is None


def test_at_rejects_naive_datetime() -> None:
    with pytest.raises(ScheduleError, match="时区"):
        At(datetime(2026, 1, 1, 12, 0))


def test_cron_every_five_minutes() -> None:
    cron = Cron("*/5 * * * *")
    assert cron.next_after(BASE.replace(minute=2)) == BASE.replace(minute=5)


def test_cron_daily_at_three() -> None:
    cron = Cron("0 3 * * *")
    assert cron.next_after(BASE) == datetime(2026, 1, 2, 3, 0, tzinfo=timezone.utc)


def test_cron_minute_scan_stays_inside_the_hour() -> None:
    """分钟用尽后要回到外层跳到下一天，不能返回「下一小时的整点」。

    ``0 10 * * *`` 在 10:00 那一刻触发的下一分钟起算：小时 10 命中、但分钟 0 已经过去，
    正确结果是**次日** 10:00。曾经的实现把分钟扫描一路加到 11:00 就返回，漏掉了
    「跨出这一小时之后 hour 已不再匹配」这一步——客户端拿这个错误的「下次执行」
    会在 11:00 多跑一次。``30 9 * * *`` 在 09:10 仍应返回当天的 09:30（同小时内命中）。
    """
    daily_at_ten = Cron("0 10 * * *")
    next_day_ten = datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc)
    assert daily_at_ten.next_after(datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)) == next_day_ten
    assert daily_at_ten.next_after(datetime(2026, 1, 1, 10, 3, tzinfo=timezone.utc)) == next_day_ten
    assert Cron("30 9 * * *").next_after(
        datetime(2026, 1, 1, 9, 10, tzinfo=timezone.utc)
    ) == datetime(2026, 1, 1, 9, 30, tzinfo=timezone.utc)


def test_cron_day_and_weekday_are_union() -> None:
    """POSIX 语义：日与周同时受限时取「或」，不是「与」。"""
    cron = Cron("0 0 1 * 1")  # 每月 1 号 或 每周一
    # 2026-01-02 是周五；下一个 1 号或周一是 2026-01-05（周一）
    assert cron.next_after(BASE) == datetime(2026, 1, 5, 0, 0, tzinfo=timezone.utc)


def test_cron_weekday_only() -> None:
    cron = Cron("0 12 * * 0")  # 每周日中午；2026-01-01 是周四
    assert cron.next_after(BASE) == datetime(2026, 1, 4, 12, 0, tzinfo=timezone.utc)


def test_cron_month_rollover() -> None:
    cron = Cron("0 0 1 3 *")  # 每年 3 月 1 日
    assert cron.next_after(BASE) == datetime(2026, 3, 1, 0, 0, tzinfo=timezone.utc)


def test_cron_impossible_date_returns_none() -> None:
    """2 月 30 日永远不会到来——不能死循环，也不能瞎猜。"""
    assert Cron("0 0 30 2 *").next_after(BASE) is None


@pytest.mark.parametrize(
    "expr",
    [
        "* * * *",  # 字段数不足
        "* * * * * *",  # 字段数过多
        "60 * * * *",  # 分钟越界
        "* 24 * * *",  # 小时越界
        "*/0 * * * *",  # 步长为 0
        "a * * * *",  # 非数字
        "5-1 * * * *",  # 区间反向
    ],
)
def test_cron_rejects_invalid(expr: str) -> None:
    with pytest.raises(CronError):
        Cron(expr)


def test_cron_accepts_lists_and_steps() -> None:
    cron = Cron("1-5,10 */2 * * *")
    assert cron.next_after(BASE.replace(minute=0, hour=2)) == BASE.replace(minute=1, hour=2)
    assert cron.next_after(BASE.replace(minute=0, hour=3)) == BASE.replace(minute=1, hour=4)


def test_cron_weekday_seven_means_sunday() -> None:
    """POSIX 允许用 7 表示周日；不归一的话这类表达式永远匹配不上。"""
    sunday = datetime(2026, 1, 4, 9, 30, tzinfo=timezone.utc)  # 2026-01-04 是周日
    monday = datetime(2026, 1, 5, 9, 30, tzinfo=timezone.utc)

    assert Cron("30 9 * * 7").matches(sunday)
    assert Cron("30 9 * * 0").matches(sunday)
    assert not Cron("30 9 * * 7").matches(monday)


def test_matches_agrees_with_next_after() -> None:
    """同一个口径：说「现在该触发」的时刻，必须正好是「上一分钟之后的下一个」。"""
    cron = Cron("0 0 1 * 1")  # 每月 1 号 或 每周一
    monday = datetime(2026, 1, 5, 0, 0, tzinfo=timezone.utc)

    assert cron.matches(monday)
    assert cron.next_after(monday - timedelta(minutes=1)) == monday
    # 秒/微秒不为零不影响「这一刻是否命中」——按分钟判
    assert cron.matches(monday.replace(second=42, microsecond=7))


# ------------------------------------------------------------------ 调度核心
def test_tick_fires_when_due() -> None:
    scheduler, _now = make_scheduler()
    calls: list[int] = []
    scheduler.add(Job("j", Interval(10), lambda: calls.append(1)))

    assert scheduler.tick(BASE) == ()  # 刚注册，还没到点
    records = scheduler.tick(BASE + timedelta(seconds=10))

    assert len(calls) == 1
    assert records[0].ok is True
    assert records[0].job_id == "j"


def test_tick_advances_next_run() -> None:
    scheduler, _now = make_scheduler()
    scheduler.add(Job("j", Interval(10), lambda: None))
    scheduler.tick(BASE + timedelta(seconds=10))

    assert scheduler.next_run_of("j") == BASE + timedelta(seconds=20)


def test_tick_does_not_repeat_within_one_call() -> None:
    """同一次 tick 里一个任务最多跑一次：错过 10 次不会灌 10 次。"""
    scheduler, _now = make_scheduler()
    calls: list[int] = []
    scheduler.add(Job("j", Interval(10), lambda: calls.append(1)))

    scheduler.tick(BASE + timedelta(seconds=100))

    assert len(calls) == 1


def test_handler_failure_is_recorded_not_raised() -> None:
    scheduler, _now = make_scheduler()

    def boom() -> None:
        raise ValueError("炸了")

    scheduler.add(Job("bad", Interval(1), boom))
    scheduler.add(Job("good", Interval(1), lambda: None))

    records = scheduler.tick(BASE + timedelta(seconds=1))

    by_id = {record.job_id: record for record in records}
    assert by_id["bad"].ok is False
    assert "ValueError" in (by_id["bad"].error or "")
    assert by_id["good"].ok is True, "一个任务失败不该影响其他任务"


def test_max_runs_stops_job() -> None:
    scheduler, _now = make_scheduler()
    calls: list[int] = []
    scheduler.add(Job("j", Interval(1), lambda: calls.append(1), max_runs=2))

    for second in (1, 2, 3):
        scheduler.tick(BASE + timedelta(seconds=second))

    assert len(calls) == 2
    assert scheduler.get("j").enabled is False
    assert scheduler.next_run_of("j") is None


def test_overlap_is_skipped() -> None:
    """上一次还没跑完时，不并发跑同一个任务。"""
    scheduler, _now = make_scheduler()
    inner: list = []

    def slow() -> None:
        # 执行期间又发生一次 tick：此时本任务仍标记为 running
        inner.extend(scheduler.tick(BASE + timedelta(seconds=11)))

    scheduler.add(Job("j", Interval(10), slow))
    scheduler.tick(BASE + timedelta(seconds=10))

    assert len(inner) == 1
    assert inner[0].skipped is True
    assert "尚未结束" in (inner[0].error or "")


# ------------------------------------------------------------------ misfire
def test_misfire_skip_runs_once() -> None:
    scheduler, _now = make_scheduler()
    calls: list[int] = []
    scheduler.add(Job("j", Interval(10), lambda: calls.append(1), misfire=MisfirePolicy.SKIP))

    scheduler.tick(BASE + timedelta(seconds=100))

    assert len(calls) == 1
    # 相位重置：从 now 起算，而不是从原来的相位
    assert scheduler.next_run_of("j") == BASE + timedelta(seconds=110)


def test_misfire_all_catches_up_every_missed_point() -> None:
    scheduler, _now = make_scheduler()
    calls: list[int] = []
    scheduler.add(Job("j", Interval(10), lambda: calls.append(1), misfire=MisfirePolicy.ALL))

    # 10..100 共 10 个触发点全部补上
    scheduler.tick(BASE + timedelta(seconds=100))

    assert len(calls) == 10
    assert scheduler.next_run_of("j") == BASE + timedelta(seconds=110)


def test_misfire_all_is_capped() -> None:
    """上限保护：极端积压时不会把进程拖死。"""
    scheduler, _now = make_scheduler()
    calls: list[int] = []
    scheduler.add(Job("j", Interval(1), lambda: calls.append(1), misfire=MisfirePolicy.ALL))

    scheduler.tick(BASE + timedelta(days=1))

    assert len(calls) == 1000  # _missed_points 的 limit


# ------------------------------------------------------------------ 增删与暂停
def test_duplicate_job_rejected() -> None:
    scheduler, _now = make_scheduler()
    scheduler.add(Job("j", Interval(1), lambda: None))
    with pytest.raises(DuplicateJobError):
        scheduler.add(Job("j", Interval(1), lambda: None))


def test_remove_stops_firing() -> None:
    scheduler, _now = make_scheduler()
    calls: list[int] = []
    scheduler.add(Job("j", Interval(1), lambda: calls.append(1)))

    assert scheduler.remove("j") is True
    scheduler.tick(BASE + timedelta(seconds=5))

    assert calls == []
    assert scheduler.remove("j") is False


def test_pause_and_resume() -> None:
    scheduler, _now = make_scheduler()
    calls: list[int] = []
    scheduler.add(Job("j", Interval(1), lambda: calls.append(1)))

    scheduler.pause("j")
    scheduler.tick(BASE + timedelta(seconds=5))
    assert calls == []

    scheduler.resume("j")
    scheduler.tick(BASE + timedelta(seconds=10))
    assert len(calls) == 1


def test_next_due_reports_earliest() -> None:
    scheduler, _now = make_scheduler()
    scheduler.add(Job("far", Interval(100), lambda: None))
    scheduler.add(Job("near", Interval(10), lambda: None))

    assert scheduler.next_due(BASE).job_id == "near"


def test_instances_are_isolated() -> None:
    left, _ = make_scheduler()
    right, _ = make_scheduler()
    calls: list[str] = []

    left.add(Job("j", Interval(1), lambda: calls.append("left")))
    right.tick(BASE + timedelta(seconds=10))

    assert calls == [], "B 的 tick 不该触发 A 的任务"


# ------------------------------------------------------------------ 后台驱动
def test_start_and_stop() -> None:
    scheduler, _now = make_scheduler()
    scheduler.add(Job("j", Interval(0.01), lambda: None))

    scheduler.start(interval=0.01)
    try:
        assert scheduler.is_running is True
        # 重复 start 不建第二个线程
        scheduler.start(interval=0.01)
        assert scheduler.is_running is True
    finally:
        scheduler.stop()

    assert scheduler.is_running is False


def test_stop_is_idempotent() -> None:
    scheduler, _now = make_scheduler()
    scheduler.stop()
    scheduler.stop()  # 未启动时也要能调，不抛异常
    assert scheduler.is_running is False


def test_import_does_not_start_threads() -> None:
    """import 之后不得凭空多出调度线程。"""
    before = {thread.name for thread in threading.enumerate()}
    import apexpilot.kernel.scheduler  # noqa: F401

    after = {thread.name for thread in threading.enumerate()}
    assert after == before
