"""定时任务的管理面。

调度在 ``kernel/scheduler``，这里只负责三件事：**任务从哪来、跑过什么、重启后怎么回来**。

两处顺序是有意的，写反了会留下难查的状态：

- ``add``：先落库，再装调度器。反过来的话落库失败会剩下一个「只活这一进程」的任务，
  重启即消失，而且没有任何记录说明它存在过。
- ``remove``：先摘调度器，再删库。反过来的话删库成功后摘除失败，任务还在跑，
  但管理面已经查不到它了。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any, Callable

from apexpilot.kernel import DuplicateJobError, Job, RunRecord, ScheduleError, Scheduler

from .handlers import HandlerRegistry
from .models import JobSpec, JobView, RestoreReport, parse_schedule
from .stores import ScheduleStore

__all__ = ("ScheduleService",)


class ScheduleService:
    """定时任务管理面。"""

    def __init__(
        self,
        scheduler: Scheduler,
        store: ScheduleStore,
        handlers: HandlerRegistry | None = None,
    ) -> None:
        self._scheduler = scheduler
        self._store = store
        self._handlers = handlers if handlers is not None else HandlerRegistry()

    # ---------------------------------------------------------------- 处理器
    def register_handler(self, name: str, fn: Callable[[], Any]) -> None:
        self._handlers.register(name, fn)

    @property
    def handlers(self) -> HandlerRegistry:
        return self._handlers

    # ---------------------------------------------------------------- 任务增删
    def add(self, spec: JobSpec) -> Job:
        """新增任务：先确认处理器存在，再落库，最后装进调度器。"""
        if any(existing.job_id == spec.job_id for existing in self._store.jobs()):
            raise DuplicateJobError(f"任务 {spec.job_id!r} 已存在")

        job = self._build_job(spec)  # 处理器缺失在这里抛错——早于落库，不留脏数据
        self._store.save_job(spec)
        try:
            self._scheduler.add(job)
        except DuplicateJobError:
            # 调度器里已经有同名任务：回滚刚落库的那条，保持两边一致
            self._store.delete_job(spec.job_id)
            raise
        return job

    def remove(self, job_id: str) -> bool:
        """删除任务：先摘调度器，再删库。"""
        removed = self._scheduler.remove(job_id)
        deleted = self._store.delete_job(job_id)
        return removed or deleted

    def pause(self, job_id: str) -> None:
        """暂停。**先落库**：库里不记下来，重启后会被「治好」，使用者会以为暂停失效。"""
        spec = self._require_spec(job_id)
        self._store.save_job(replace(spec, enabled=False))
        try:
            self._scheduler.pause(job_id)
        except ScheduleError:
            pass  # 本来就没装进调度器，只改库即可

    def resume(self, job_id: str) -> None:
        spec = self._require_spec(job_id)
        updated = replace(spec, enabled=True)
        self._store.save_job(updated)
        try:
            self._scheduler.resume(job_id)
        except ScheduleError:
            # 不在调度器里（比如启动时处理器未就绪），这里补装
            self._scheduler.add(self._build_job(updated))

    # ---------------------------------------------------------------- 查询
    def jobs(self) -> tuple[JobView, ...]:
        views: list[JobView] = []
        for spec in self._store.jobs():
            try:
                self._scheduler.get(spec.job_id)
            except ScheduleError:
                views.append(JobView(spec=spec, scheduled=False))
                continue
            views.append(
                JobView(
                    spec=spec,
                    next_run=self._scheduler.next_run_of(spec.job_id),
                    runs=self._scheduler.runs_of(spec.job_id),
                    scheduled=True,
                )
            )
        return tuple(views)

    def runs(self, job_id: str | None = None, limit: int = 100) -> tuple[RunRecord, ...]:
        return self._store.runs(job_id, limit)

    # ---------------------------------------------------------------- 执行
    def tick(self, moment: datetime | None = None) -> tuple[RunRecord, ...]:
        """跑一次调度，并把结果写进执行记录。

        ``scheduler.tick`` 自己不会落库——内核不认识任何存储，这是有意的分层。
        """
        records = self._scheduler.tick(moment)
        for record in records:
            self._store.append_run(record)
        return records

    # ---------------------------------------------------------------- 恢复
    def restore(self) -> RestoreReport:
        """把库里的任务装回调度器。

        ``next_run`` 由调度器按当前时间重算，不是从上次执行时间续——停机期间错过的
        时刻交给 ``misfire`` 策略处理，让「重启」与「迟到」共用一套语义。
        """
        restored: list[str] = []
        skipped: list[tuple[str, str]] = []

        for spec in self._store.jobs():
            if not spec.enabled:
                skipped.append((spec.job_id, "已暂停，不装入调度器"))
                continue
            try:
                job = self._build_job(spec)
            except ScheduleError as exc:
                # 表达式坏了、或处理器没注册：跳过并如实报告，不拿哑函数顶上
                skipped.append((spec.job_id, str(exc)))
                continue
            try:
                self._scheduler.add(job)
            except DuplicateJobError:
                skipped.append((spec.job_id, "已在调度器中"))
                continue
            restored.append(spec.job_id)

        return RestoreReport(restored=tuple(restored), skipped=tuple(skipped))

    # ---------------------------------------------------------------- 内部
    def _require_spec(self, job_id: str) -> JobSpec:
        for spec in self._store.jobs():
            if spec.job_id == job_id:
                return spec
        raise ScheduleError(f"任务 {job_id!r} 不存在")

    def _build_job(self, spec: JobSpec) -> Job:
        return Job(
            job_id=spec.job_id,
            schedule=parse_schedule(spec.schedule),
            handler=self._handlers.resolve(spec.handler_ref),
            misfire=spec.misfire_policy,
            max_runs=spec.max_runs,
            enabled=spec.enabled,
        )
