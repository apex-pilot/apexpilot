"""定时任务管理模块：定义持久化、执行记录、重启恢复。

「重启」在这里用「同一个 store + 换一个 Scheduler」模拟——这正是真实场景的样子：
进程没了，调度器没了，库还在。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from apexpilot.kernel import (
    At,
    Cron,
    DuplicateJobError,
    Interval,
    ScheduleError,
    Scheduler,
    Settings,
    create_app,
)
from apexpilot.modules.schedule import (
    MANIFEST,
    DuplicateHandlerError,
    HandlerRegistry,
    JobSpec,
    MemoryScheduleStore,
    ScheduleService,
    SqlScheduleStore,
    UnknownHandlerError,
    format_schedule,
    parse_schedule,
    register,
)

BASE = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


class SqliteRelationalStore:
    """``kernel.RelationalStore`` 的最小实现，只为测试 SQL 后端。

    用标准库 sqlite3：既证明协议可被真实驱动满足，又不给 SDK 增加依赖。
    """

    def __init__(self) -> None:
        self._conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row

    def execute(self, sql: str, params: tuple = ()) -> int:  # noqa: ANN401
        cursor = self._conn.execute(sql, tuple(params))
        return max(cursor.rowcount, 0)

    def query(self, sql: str, params: tuple = ()) -> list[dict]:  # noqa: ANN401
        return [dict(row) for row in self._conn.execute(sql, tuple(params))]

    @contextmanager
    def transaction(self):  # noqa: ANN201
        self._conn.execute("BEGIN")
        try:
            yield
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")


def make_service(store=None, *, now=None):  # noqa: ANN001, ANN201
    clock = (lambda: now[0]) if now is not None else (lambda: BASE)
    scheduler = Scheduler(clock=clock)
    return ScheduleService(scheduler, store or MemoryScheduleStore()), scheduler


# ------------------------------------------------------------------ 表达式序列化
@pytest.mark.parametrize(
    "schedule",
    [
        Interval(60),
        Interval(0.5),
        At(BASE + timedelta(hours=1)),
        Cron("0 3 * * *"),
        Cron("*/5 * * * *"),
    ],
)
def test_schedule_roundtrip(schedule) -> None:  # noqa: ANN001
    restored = parse_schedule(format_schedule(schedule))
    if isinstance(schedule, Interval):
        assert restored.seconds == schedule.seconds
    elif isinstance(schedule, At):
        assert restored.when == schedule.when
    else:
        assert restored.expr == schedule.expr


@pytest.mark.parametrize(
    "text",
    ["60", "interval:abc", "at:不是时间", "cron:坏表达式", "unknown:1", "interval:-5"],
)
def test_parse_schedule_rejects_invalid(text: str) -> None:
    with pytest.raises(ScheduleError):
        parse_schedule(text)


def test_job_spec_validates_at_construction() -> None:
    with pytest.raises(ScheduleError):
        JobSpec(job_id="j", schedule="cron:坏", handler_ref="h")
    with pytest.raises(ScheduleError, match="misfire"):
        JobSpec(job_id="j", schedule="interval:1", handler_ref="h", misfire="maybe")
    with pytest.raises(ScheduleError, match="max_runs"):
        JobSpec(job_id="j", schedule="interval:1", handler_ref="h", max_runs=0)


# ------------------------------------------------------------------ add / remove
def test_add_persists_and_schedules() -> None:
    service, scheduler = make_service()
    service.register_handler("h", lambda: None)

    service.add(JobSpec(job_id="j", schedule="interval:10", handler_ref="h"))

    assert [spec.job_id for spec in service._store.jobs()] == ["j"]  # noqa: SLF001 - 验证持久化
    assert scheduler.get("j").job_id == "j"


def test_add_rejects_duplicate() -> None:
    service, _scheduler = make_service()
    service.register_handler("h", lambda: None)
    service.add(JobSpec(job_id="j", schedule="interval:10", handler_ref="h"))

    with pytest.raises(DuplicateJobError):
        service.add(JobSpec(job_id="j", schedule="interval:20", handler_ref="h"))

    assert len(service._store.jobs()) == 1  # noqa: SLF001


def test_add_unknown_handler_leaves_no_record() -> None:
    """处理器不存在时拒绝落库——不留「重启后永远恢复不了」的脏数据。"""
    service, _scheduler = make_service()

    with pytest.raises(UnknownHandlerError):
        service.add(JobSpec(job_id="j", schedule="interval:10", handler_ref="missing"))

    assert service._store.jobs() == ()  # noqa: SLF001


def test_remove_clears_both_sides() -> None:
    service, scheduler = make_service()
    service.register_handler("h", lambda: None)
    service.add(JobSpec(job_id="j", schedule="interval:10", handler_ref="h"))

    assert service.remove("j") is True

    assert service._store.jobs() == ()  # noqa: SLF001
    with pytest.raises(ScheduleError):
        scheduler.get("j")


def test_pause_persists_enabled_flag() -> None:
    store = MemoryScheduleStore()
    service, _scheduler = make_service(store)
    service.register_handler("h", lambda: None)
    service.add(JobSpec(job_id="j", schedule="interval:10", handler_ref="h"))

    service.pause("j")

    assert store.jobs()[0].enabled is False, "暂停必须落库，否则重启后会被治好"

    # 新起来的进程（新 service 读同一个库）看到的仍然是暂停状态
    fresh, _ = make_service(store)
    fresh.register_handler("h", lambda: None)
    report = fresh.restore()
    assert report.restored == ()
    assert any(job_id == "j" for job_id, _reason in report.skipped)


def test_resume_reinstalls_when_missing() -> None:
    service, scheduler = make_service()
    service.register_handler("h", lambda: None)
    service.add(JobSpec(job_id="j", schedule="interval:10", handler_ref="h"))
    service.pause("j")
    assert scheduler.next_run_of("j") is None

    service.resume("j")

    assert scheduler.next_run_of("j") is not None


# ------------------------------------------------------------------ runs
def test_tick_records_runs() -> None:
    service, _scheduler = make_service()
    service.register_handler("h", lambda: None)
    service.add(JobSpec(job_id="j", schedule="interval:10", handler_ref="h"))

    service.tick(BASE + timedelta(seconds=10))

    records = service.runs()
    assert len(records) == 1
    assert records[0].job_id == "j"
    assert records[0].ok is True


def test_tick_records_failures() -> None:
    service, _scheduler = make_service()

    def boom() -> None:
        raise ValueError("炸了")

    service.register_handler("boom", boom)
    service.add(JobSpec(job_id="j", schedule="interval:10", handler_ref="boom"))

    service.tick(BASE + timedelta(seconds=10))

    records = service.runs()
    assert records[0].ok is False
    assert "ValueError" in (records[0].error or "")


def test_runs_filter_and_order() -> None:
    service, _scheduler = make_service()
    service.register_handler("a", lambda: None)
    service.register_handler("b", lambda: None)
    service.add(JobSpec(job_id="ja", schedule="interval:1", handler_ref="a"))
    service.add(JobSpec(job_id="jb", schedule="interval:1", handler_ref="b"))

    service.tick(BASE + timedelta(seconds=1))
    service.tick(BASE + timedelta(seconds=2))

    all_runs = service.runs()
    assert len(all_runs) == 4
    # 正序：最早的在前
    assert [record.started_at for record in all_runs] == sorted(
        record.started_at for record in all_runs
    )

    only_a = service.runs("ja")
    assert len(only_a) == 2
    assert {record.job_id for record in only_a} == {"ja"}

    assert len(service.runs(limit=1)) == 1


def test_memory_store_caps_runs() -> None:
    store = MemoryScheduleStore(max_runs=3)
    service, _scheduler = make_service(store)
    service.register_handler("h", lambda: None)
    service.add(JobSpec(job_id="j", schedule="interval:1", handler_ref="h"))

    for second in range(1, 8):
        service.tick(BASE + timedelta(seconds=second))

    assert len(service.runs()) == 3


# ------------------------------------------------------------------ 恢复
def test_restore_brings_jobs_back() -> None:
    store = MemoryScheduleStore()
    first, _ = make_service(store)
    first.register_handler("h", lambda: None)
    first.add(JobSpec(job_id="j", schedule="interval:10", handler_ref="h"))

    # 「重启」：store 不变，调度器与 service 全新
    second, scheduler = make_service(store)
    second.register_handler("h", lambda: None)
    report = second.restore()

    assert report.restored == ("j",)
    assert report.skipped == ()
    assert report.ok is True
    assert scheduler.next_run_of("j") is not None, "恢复后 next_run 必须重算"


def test_restore_skips_missing_handler() -> None:
    store = MemoryScheduleStore()
    first, _ = make_service(store)
    first.register_handler("h", lambda: None)
    first.add(JobSpec(job_id="j", schedule="interval:10", handler_ref="h"))

    second, _scheduler = make_service(store)  # 故意不注册处理器
    report = second.restore()

    assert report.restored == ()
    assert [job_id for job_id, _reason in report.skipped] == ["j"]
    assert "未注册" in report.skipped[0][1]


def test_restore_is_idempotent() -> None:
    store = MemoryScheduleStore()
    first, _ = make_service(store)
    first.register_handler("h", lambda: None)
    first.add(JobSpec(job_id="j", schedule="interval:10", handler_ref="h"))

    second, _scheduler = make_service(store)
    second.register_handler("h", lambda: None)

    assert second.restore().restored == ("j",)
    again = second.restore()

    assert again.restored == ()
    assert [job_id for job_id, _reason in again.skipped] == ["j"]


def test_restored_job_actually_fires() -> None:
    store = MemoryScheduleStore()
    now = [BASE]

    first, _ = make_service(store, now=now)
    first.register_handler("h", lambda: None)
    first.add(JobSpec(job_id="j", schedule="interval:10", handler_ref="h"))

    second, _scheduler = make_service(store, now=now)
    second.register_handler("h", lambda: None)
    second.restore()

    records = second.tick(BASE + timedelta(seconds=10))

    assert len(records) == 1
    assert records[0].job_id == "j"


# ------------------------------------------------------------------ JobView
def test_job_view_reports_runtime_state() -> None:
    service, _scheduler = make_service()
    service.register_handler("h", lambda: None)
    service.add(JobSpec(job_id="j", schedule="interval:10", handler_ref="h"))
    service.tick(BASE + timedelta(seconds=10))

    view = service.jobs()[0]

    assert view.scheduled is True
    assert view.next_run is not None
    assert view.runs == 1
    payload = view.to_dict()
    assert payload["job_id"] == "j"
    assert payload["enabled"] is True


# ------------------------------------------------------------------ SQL 后端
def test_sql_store_creates_schema_and_roundtrips() -> None:
    raw = SqliteRelationalStore()
    store = SqlScheduleStore(raw, table_prefix="t1")
    service, _scheduler = make_service(store)
    service.register_handler("h", lambda: None)

    service.add(JobSpec(job_id="j", schedule="cron:0 3 * * *", handler_ref="h", max_runs=5))
    loaded = store.jobs()

    assert len(loaded) == 1
    assert loaded[0].schedule == "cron:0 3 * * *"
    assert loaded[0].max_runs == 5
    assert store.jobs_table == "t1_jobs"
    assert store.runs_table == "t1_runs"


def test_sql_store_records_runs() -> None:
    raw = SqliteRelationalStore()
    store = SqlScheduleStore(raw)
    service, _scheduler = make_service(store)
    service.register_handler("h", lambda: None)
    service.add(JobSpec(job_id="j", schedule="interval:1", handler_ref="h"))

    service.tick(BASE + timedelta(seconds=1))
    service.tick(BASE + timedelta(seconds=2))

    assert len(service.runs()) == 2
    assert len(service.runs("j", limit=1)) == 1


def test_sql_store_prune() -> None:
    raw = SqliteRelationalStore()
    store = SqlScheduleStore(raw)

    from apexpilot.kernel import RunRecord

    for index in range(5):
        store.append_run(
            RunRecord(
                job_id="j",
                scheduled_at=f"2026-01-01T00:00:0{index}+00:00",
                started_at=f"2026-01-01T00:00:0{index}+00:00",
                ok=True,
            )
        )

    removed = store.prune_runs(keep=2)

    assert removed == 3
    assert len(store.runs()) == 2


def test_sql_store_is_a_schedule_store() -> None:
    from apexpilot.modules.schedule import ScheduleStore

    assert isinstance(SqlScheduleStore(SqliteRelationalStore()), ScheduleStore)
    assert isinstance(MemoryScheduleStore(), ScheduleStore)


# ------------------------------------------------------------------ 模块装配
def test_register_adds_manifest() -> None:
    app = create_app(Settings(app_name="sched", env="test"))

    register(app)

    manifest = app.ctx.modules.get("schedule")
    assert manifest.id == MANIFEST.id
    assert manifest.provides == MANIFEST.provides


def test_manifest_abi_matches_host() -> None:
    assert MANIFEST.abi == f"{MANIFEST.abi.split('.')[0]}.{MANIFEST.abi.split('.')[1]}"
    # ABI 必须是宿主支持的主版本
    from apexpilot.kernel.abi import SUPPORTED_ABI

    assert MANIFEST.abi.startswith(f"{SUPPORTED_ABI[0]}.")


def test_handler_registry_rejects_duplicates() -> None:
    registry = HandlerRegistry()
    registry.register("h", lambda: None)
    with pytest.raises(DuplicateHandlerError):
        registry.register("h", lambda: None)
    registry.replace("h", lambda: 1)  # 显式替换可以
    assert registry.has("h")
