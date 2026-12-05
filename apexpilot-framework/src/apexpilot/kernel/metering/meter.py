"""计量器：记录事件、按维度聚合、配额判定。

两条设计决定值得说明：

1. **聚合与明细分开**。内部用 ``dict[聚合键, UsageTotal]`` 做聚合，明细另外可选保存。
   只存明细的话，一个长跑的多租户进程十几万条事件是一定的，而绝大多数查询只是
   「某个租户总共花了多少 token」——不需要遍历全部历史。

2. **落库失败不抛**。计量是旁路：计费系统抖动不应该让一次正常对话失败。
   但静默丢数据同样不可接受，所以失败会计入 ``dropped`` 并可选回调告警。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Protocol, runtime_checkable

from .errors import QuotaExceededError
from .models import MeterEntry, Quota, UsageEvent, UsageTotal

__all__ = ("Meter", "Recorder")


@runtime_checkable
class Recorder(Protocol):
    """把事件写到外部（日志、关系库、计费系统）。

    实现必须幂等或容忍重复：重试路径上同一事件可能被写两次。
    """

    def write(self, event: UsageEvent) -> None: ...


class Meter:
    """一个 app 一份。**不要**用模块级全局实例——那会破坏一进程多 app 的隔离。"""

    __slots__ = (
        "_clock",
        "_dropped",
        "_events",
        "_lock",
        "_max_events",
        "_on_error",
        "_recorder",
        "_totals",
    )

    def __init__(
        self,
        *,
        recorder: Recorder | None = None,
        max_events: int = 0,
        on_error: Callable[[UsageEvent, Exception], None] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """
        :param recorder: 外部落库入。不传则只在内存聚合。
        :param max_events: 保留多少条明细。默认 0 表示不留明细（只聚合，最省内存）；
            需要审计时设成正数，用 ``history()`` 读。
        :param on_error: 落库失败时的告警回调。不传则只累加 ``dropped``。
        :param clock: 计时函数，测试可注入以免真等。
        """
        if max_events < 0:
            raise ValueError(f"max_events 不能为负，当前为 {max_events!r}")
        self._recorder = recorder
        self._max_events = max_events
        self._events: deque[UsageEvent] | None = (
            deque(maxlen=max_events) if max_events > 0 else None
        )
        self._on_error = on_error
        self._clock: Callable[[], float] = clock if clock is not None else time.perf_counter
        self._totals: dict[tuple[str, str, str, str, str], UsageTotal] = {}
        self._dropped = 0
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ 记录
    def record(self, event: UsageEvent) -> UsageEvent:
        """记一条用量。聚合在锁内，落库在锁外。"""
        with self._lock:
            key = event.key
            self._totals[key] = self._totals.get(key, UsageTotal()) + event.as_total()
            if self._events is not None:
                self._events.append(event)

        if self._recorder is None:
            return event
        try:
            self._recorder.write(event)
        except Exception as exc:  # noqa: BLE001 - 计量是旁路，不能让业务跟着失败
            with self._lock:
                self._dropped += 1
            if self._on_error is not None:
                try:
                    self._on_error(event, exc)
                except Exception:  # noqa: BLE001 - 告警自己也炸了，那就只能认了
                    pass
        return event

    def record_usage(
        self,
        kind: str,
        name: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        calls: int = 1,
        duration: float = 0.0,
        ok: bool = True,
        app_id: str = "",
        tenant: str = "",
        user: str = "",
        labels: dict[str, str] | None = None,
    ) -> UsageEvent:
        """便捷入口，省掉手工拼 ``UsageEvent``。"""
        return self.record(
            UsageEvent(
                kind=kind,
                name=name,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                calls=calls,
                duration=duration,
                ok=ok,
                app_id=app_id,
                tenant=tenant,
                user=user,
                labels=labels or {},
            )
        )

    @contextmanager
    def timed(
        self,
        kind: str,
        name: str,
        **dims: object,
    ) -> Iterator[None]:
        """圈住一段代码并自动记耗时与成败。

        失败也会记（``ok=False``）——只统计成功的调用，会把「重试很多次才成」的
        真实成本算少。
        """
        started = self._clock()
        ok = True
        try:
            yield
        except BaseException:
            ok = False
            raise
        finally:
            elapsed = self._clock() - started
            self.record(UsageEvent(kind=kind, name=name, duration=elapsed, ok=ok, **dims))  # type: ignore[arg-type]

    # ------------------------------------------------------------------ 查询
    def totals(
        self,
        *,
        kind: str | None = None,
        name: str | None = None,
        app_id: str | None = None,
        tenant: str | None = None,
        user: str | None = None,
    ) -> UsageTotal:
        """按任意维度组合汇总。不传的维度表示「不限」。"""
        with self._lock:
            items = list(self._totals.items())

        total = UsageTotal()
        for key, value in items:
            if self._matches(key, kind, name, app_id, tenant, user):
                total = total + value
        return total

    def entries(self) -> tuple[MeterEntry, ...]:
        """全部聚合项，按 (kind, name, app_id, tenant, user) 排序。"""
        with self._lock:
            items = sorted(self._totals.items())
        return tuple(
            MeterEntry(
                kind=key[0],
                name=key[1],
                app_id=key[2],
                tenant=key[3],
                user=key[4],
                total=value,
            )
            for key, value in items
        )

    def history(self) -> tuple[UsageEvent, ...]:
        """明细。构造时 ``max_events=0``（默认）则永远为空。"""
        with self._lock:
            return tuple(self._events) if self._events is not None else ()

    def keys(self) -> tuple[tuple[str, str, str, str, str], ...]:
        with self._lock:
            return tuple(sorted(self._totals))

    @staticmethod
    def _matches(
        key: tuple[str, str, str, str, str],
        kind: str | None,
        name: str | None,
        app_id: str | None,
        tenant: str | None,
        user: str | None,
    ) -> bool:
        return (
            (kind is None or key[0] == kind)
            and (name is None or key[1] == name)
            and (app_id is None or key[2] == app_id)
            and (tenant is None or key[3] == tenant)
            and (user is None or key[4] == user)
        )

    # ------------------------------------------------------------------ 配额
    def check(
        self,
        quota: Quota,
        *,
        kind: str | None = None,
        name: str | None = None,
        app_id: str | None = None,
        tenant: str | None = None,
        user: str | None = None,
    ) -> UsageTotal:
        """超限则抛 :class:`QuotaExceededError`，否则返回当前汇总。"""
        total = self.totals(
            kind=kind, name=name, app_id=app_id, tenant=tenant, user=user
        )
        reason = quota.exceeded_by(total)
        if reason is not None:
            raise QuotaExceededError(reason, quota=quota, total=total)
        return total

    def would_exceed(
        self,
        quota: Quota,
        *,
        tokens: int = 0,
        calls: int = 0,
        duration: float = 0.0,
        kind: str | None = None,
        name: str | None = None,
        app_id: str | None = None,
        tenant: str | None = None,
        user: str | None = None,
    ) -> str | None:
        """调用前预判会不会超。返回原因或 ``None``，**不抛**。"""
        total = self.totals(
            kind=kind, name=name, app_id=app_id, tenant=tenant, user=user
        )
        return quota.would_exceed(total, tokens=tokens, calls=calls, duration=duration)

    # ------------------------------------------------------------------ 运维
    @property
    def dropped(self) -> int:
        """落库失败的条数。持续大于 0 说明 recorder 有问题，该告警。"""
        with self._lock:
            return self._dropped

    def reset(self) -> None:
        """清空聚合与明细。**不动** ``dropped``（那是故障计数，不该被重置掩盖）。"""
        with self._lock:
            self._totals.clear()
            if self._events is not None:
                self._events.clear()
