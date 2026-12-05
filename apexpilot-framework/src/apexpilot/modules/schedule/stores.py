"""任务定义与执行记录的存储。

两种实现，同一个协议：

- :class:`MemoryScheduleStore` —— 测试与单机临时用，runs 是环形缓冲
- :class:`SqlScheduleStore` —— 生产用，走 ``kernel.RelationalStore`` 协议

SQL 实现**不 import 任何数据库驱动**：它只认 ``execute`` / ``query`` / ``transaction``
三个动作，驱动由 adapters 提供。占位符统一用 ``?``（sqlite 风格），其他风格的驱动
在适配层转换——把驱动差异关在适配层里，是这个协议存在的意义。
"""

from __future__ import annotations

import threading
from collections import deque
from typing import Protocol, Sequence, runtime_checkable

from apexpilot.kernel import RelationalStore, RunRecord

from .models import JobSpec

__all__ = ("ScheduleStore", "MemoryScheduleStore", "SqlScheduleStore")

_JOB_COLUMNS = "job_id, schedule, handler_ref, misfire, max_runs, enabled, created_at"
_RUN_COLUMNS = "job_id, scheduled_at, started_at, ok, error, skipped"


@runtime_checkable
class ScheduleStore(Protocol):
    """任务定义与执行记录。"""

    def save_job(self, spec: JobSpec) -> None:
        """写入任务定义；已存在则覆盖（暂停/恢复要改 ``enabled``）。"""
        ...

    def delete_job(self, job_id: str) -> bool:
        """删除任务定义；返回是否真的删掉了。"""
        ...

    def jobs(self) -> tuple[JobSpec, ...]:
        """全部任务定义。"""
        ...

    def append_run(self, record: RunRecord) -> None:
        """追加一条执行记录。"""
        ...

    def runs(self, job_id: str | None = None, limit: int = 100) -> tuple[RunRecord, ...]:
        """执行记录，按时间**正序**返回（最新在最后）；``job_id`` 为 ``None`` 表示不过滤。"""
        ...

    def prune_runs(self, keep: int) -> int:
        """只保留最近 ``keep`` 条执行记录，返回删除条数。"""
        ...


def _to_record(row: dict) -> RunRecord:
    return RunRecord(
        job_id=str(row["job_id"]),
        scheduled_at=str(row["scheduled_at"]),
        started_at=str(row["started_at"]),
        ok=bool(row["ok"]),
        error=(str(row["error"]) if row.get("error") is not None else None),
        skipped=bool(row.get("skipped") or False),
    )


class MemoryScheduleStore:
    """进程内实现。

    runs 用固定容量的 deque：无上限的记录会让长跑进程的内存一路涨上去，
    而「三个月前的某次失败」在实践中没人查。
    """

    def __init__(self, *, max_runs: int = 200) -> None:
        if max_runs < 1:
            raise ValueError(f"max_runs 必须 >= 1，当前为 {max_runs!r}")
        self._lock = threading.Lock()
        self._jobs: dict[str, JobSpec] = {}
        self._runs: deque[RunRecord] = deque(maxlen=max_runs)
        self._max_runs = max_runs

    def save_job(self, spec: JobSpec) -> None:
        with self._lock:
            self._jobs[spec.job_id] = spec

    def delete_job(self, job_id: str) -> bool:
        with self._lock:
            return self._jobs.pop(job_id, None) is not None

    def jobs(self) -> tuple[JobSpec, ...]:
        with self._lock:
            return tuple(self._jobs[key] for key in sorted(self._jobs))

    def append_run(self, record: RunRecord) -> None:
        with self._lock:
            self._runs.append(record)

    def runs(self, job_id: str | None = None, limit: int = 100) -> tuple[RunRecord, ...]:
        if limit < 1:
            return ()
        with self._lock:
            items = [item for item in self._runs if job_id is None or item.job_id == job_id]
        return tuple(items[-limit:])

    def prune_runs(self, keep: int) -> int:
        if keep < 0:
            raise ValueError(f"keep 必须 >= 0，当前为 {keep!r}")
        with self._lock:
            overflow = len(self._runs) - keep
            for _ in range(max(0, overflow)):
                self._runs.popleft()
            return max(0, overflow)

    def clear(self) -> None:
        with self._lock:
            self._jobs.clear()
            self._runs.clear()


class SqlScheduleStore:
    """关系库实现。表在构造时自建（``CREATE TABLE IF NOT EXISTS``）。

    ``table_prefix`` 允许同一个库里放多个 app 的调度表——这符合「app 实例即租户」
    的边界，不必为多租户开多张库。
    """

    def __init__(self, store: RelationalStore, *, table_prefix: str = "schedule") -> None:
        if not isinstance(table_prefix, str) or not table_prefix.strip():
            raise ValueError(f"table_prefix 必须是非空字符串，当前为 {table_prefix!r}")
        self._store = store
        self._jobs_table = f"{table_prefix.strip()}_jobs"
        self._runs_table = f"{table_prefix.strip()}_runs"
        self._ensure_schema()

    @property
    def jobs_table(self) -> str:
        return self._jobs_table

    @property
    def runs_table(self) -> str:
        return self._runs_table

    def _ensure_schema(self) -> None:
        # 表名来自构造函数参数（配置），不是用户输入，因此可以拼进 SQL
        self._store.execute(
            f"CREATE TABLE IF NOT EXISTS {self._jobs_table} ("
            " job_id TEXT PRIMARY KEY,"
            " schedule TEXT NOT NULL,"
            " handler_ref TEXT NOT NULL,"
            " misfire TEXT NOT NULL,"
            " max_runs INTEGER,"
            " enabled INTEGER NOT NULL,"
            " created_at TEXT NOT NULL"
            ")"
        )
        self._store.execute(
            f"CREATE TABLE IF NOT EXISTS {self._runs_table} ("
            " seq INTEGER PRIMARY KEY AUTOINCREMENT,"
            " job_id TEXT NOT NULL,"
            " scheduled_at TEXT NOT NULL,"
            " started_at TEXT NOT NULL,"
            " ok INTEGER NOT NULL,"
            " error TEXT,"
            " skipped INTEGER NOT NULL"
            ")"
        )

    def save_job(self, spec: JobSpec) -> None:
        # 先删后插而不是依赖 INSERT OR REPLACE：后者是 SQLite 扩展语法，
        # 换 Postgres 就得改实现，违背「只认协议」的初衷。
        with self._store.transaction():
            self._store.execute(
                f"DELETE FROM {self._jobs_table} WHERE job_id = ?", (spec.job_id,)
            )
            self._store.execute(
                f"INSERT INTO {self._jobs_table} ({_JOB_COLUMNS})"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    spec.job_id,
                    spec.schedule,
                    spec.handler_ref,
                    spec.misfire,
                    spec.max_runs,
                    1 if spec.enabled else 0,
                    spec.created_at,
                ),
            )

    def delete_job(self, job_id: str) -> bool:
        affected = self._store.execute(
            f"DELETE FROM {self._jobs_table} WHERE job_id = ?", (job_id,)
        )
        return affected > 0

    def jobs(self) -> tuple[JobSpec, ...]:
        rows = self._store.query(
            f"SELECT {_JOB_COLUMNS} FROM {self._jobs_table} ORDER BY job_id"
        )
        return tuple(
            JobSpec(
                job_id=str(row["job_id"]),
                schedule=str(row["schedule"]),
                handler_ref=str(row["handler_ref"]),
                misfire=str(row["misfire"]),
                max_runs=(int(row["max_runs"]) if row["max_runs"] is not None else None),
                enabled=bool(row["enabled"]),
                created_at=str(row["created_at"]),
            )
            for row in rows
        )

    def append_run(self, record: RunRecord) -> None:
        self._store.execute(
            f"INSERT INTO {self._runs_table} ({_RUN_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?)",
            (
                record.job_id,
                record.scheduled_at,
                record.started_at,
                1 if record.ok else 0,
                record.error,
                1 if record.skipped else 0,
            ),
        )

    def runs(self, job_id: str | None = None, limit: int = 100) -> tuple[RunRecord, ...]:
        if limit < 1:
            return ()
        if job_id is None:
            rows = self._store.query(
                f"SELECT {_RUN_COLUMNS} FROM {self._runs_table} ORDER BY seq DESC LIMIT ?",
                (limit,),
            )
        else:
            rows = self._store.query(
                f"SELECT {_RUN_COLUMNS} FROM {self._runs_table}"
                " WHERE job_id = ? ORDER BY seq DESC LIMIT ?",
                (job_id, limit),
            )
        # SQL 取的是最新 N 条（倒序），返回给调用方时转成正序：读者关心的是发生顺序
        return tuple(_to_record(row) for row in reversed(tuple(rows)))

    def prune_runs(self, keep: int) -> int:
        if keep < 0:
            raise ValueError(f"keep 必须 >= 0，当前为 {keep!r}")
        # 取最新的 keep 条，删除比它们更旧的。写成 LIMIT -1 OFFSET ? 会取到最旧的那批，
        # 结果一条都删不掉——这类错误不会报错，只会让表一直涨。
        rows: Sequence = self._store.query(
            f"SELECT seq FROM {self._runs_table} ORDER BY seq DESC LIMIT ?", (keep,)
        )
        if not rows:
            return 0
        cutoff = min(int(row["seq"]) for row in rows)
        return self._store.execute(
            f"DELETE FROM {self._runs_table} WHERE seq < ?", (cutoff,)
        )
