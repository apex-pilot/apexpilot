"""周期任务：一个可重复启动/停止的后台循环。

## 为什么值得一个原语

「启动时立即跑一次、之后每 N 秒跑一次、幂等启动、停止时干净退出」这套骨架在宿主
里会被复制很多份（TTL 清理、回收站清理、产物清理、日志清理……）。复制出来的版本
很快出现分歧：有的用 ``threading.Thread`` + 每秒轮询标志位（停止要等 5 秒 join），
有的用 ``asyncio.Task`` + ``sleep``（停止立刻生效），有的忘了幂等导致热重载后跑两份
——两份清理器同时删同一批文件，日志里看不出是谁干的。

## 设计取舍

- **同步 API、异步实现**：``start()`` / ``stop()`` 阻塞到「已启动 / 已请求停止」为止，
  不要求调用方 ``await``。应用生命周期的 startup/shutdown 钩子大多是同步可调用的，
  强制异步会逼出一堆 ``asyncio.create_task`` 包裹。
- **``stop()`` 不等待**：``cancel()`` 后立即返回。等待会让 shutdown 被一个正在跑的
  清理任务拖住（它可能正卡在数据库或大目录遍历上）。需要强一致的调用方自己 ``await``
  任务的结束信号——但那属于宿主，不是原语的默认行为。
- **单次异常不打死循环**：清理/巡检类任务的失败通常是瞬时（库还没就绪、文件被占用），
  它退出后不会有任何东西再把它拉起来。``CancelledError`` 例外，必须向上抛。
- **``to_thread``**：阻塞型任务（SQLite 遍历、``shutil.rmtree``）必须扔到线程里跑，
  否则会把整个事件循环卡住——表现为「清理一开始，所有 HTTP 请求都超时」。

## 不做的事

不做 cron 表达式、不做错过补偿、不落库。需要日历语义用 ``kernel.scheduler`` 的
``Scheduler``（它认 Cron / Interval / At 与 MisfirePolicy），本模块只解决「定间隔循环」。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Any, Awaitable, Callable, Optional, Union

__all__ = ("PeriodicTask",)

# 模块级 logger 用标准库：``get_logger`` 需要 AppContext（app_name / app_id 来自实例），
# 而这里是 import 期、还没有任何实例。要求 ctx 会让 ``import apexpilot.kernel`` 直接崩。
logger = logging.getLogger(__name__)

TaskFn = Union[Callable[[], Any], Callable[[], Awaitable[Any]]]


class PeriodicTask:
    """定间隔后台任务。

    用法::

        task = PeriodicTask("ttl-cleaner", cleanup, 24 * 3600, to_thread=True)
        task.start()
        ...
        task.stop()

    :param name: 任务名（日志前缀，多任务并存时用于区分）
    :param fn: 循环体。同步函数在 ``to_thread=True`` 时投到线程池执行
    :param interval: 间隔秒数（必须 > 0）
    :param run_immediately: 启动时是否立刻执行一次（默认是——清理类任务希望
        应用一起来就把积压处理掉，而不是等满一个周期）
    :param to_thread: 循环体是否阻塞。``True`` 时用 ``asyncio.to_thread`` 执行
    :param on_error: 单次失败的钩子（默认只记 warning）；异常对象作为唯一参数
    """

    __slots__ = (
        "_name",
        "_fn",
        "_interval",
        "_run_immediately",
        "_to_thread",
        "_on_error",
        "_task",
        "_runs",
        "_failures",
    )

    def __init__(
        self,
        name: str,
        fn: TaskFn,
        interval: float,
        *,
        run_immediately: bool = True,
        to_thread: bool = False,
        on_error: Optional[Callable[[BaseException], None]] = None,
    ) -> None:
        if not name or not str(name).strip():
            raise ValueError("PeriodicTask.name 不能为空")
        if not callable(fn):
            raise TypeError(f"PeriodicTask.fn 必须可调用，当前 {type(fn).__name__}")
        if interval <= 0:
            raise ValueError(f"PeriodicTask.interval 必须为正数，当前 {interval!r}")
        self._name = str(name).strip()
        self._fn = fn
        self._interval = float(interval)
        self._run_immediately = bool(run_immediately)
        self._to_thread = bool(to_thread)
        self._on_error = on_error
        self._task: Optional["asyncio.Task[None]"] = None
        self._runs = 0
        self._failures = 0

    # ── 属性 ──────────────────────────────────────────────────────────────

    @property
    def name(self) -> str:
        return self._name

    @property
    def interval(self) -> float:
        return self._interval

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def runs(self) -> int:
        """已执行的轮次（含失败的）。"""
        return self._runs

    @property
    def failures(self) -> int:
        """失败的轮次。"""
        return self._failures

    # ── 生命周期 ──────────────────────────────────────────────────────────

    def start(self) -> bool:
        """启动循环。返回 ``True`` 表示本次真的启动了。

        幂等：已在运行时返回 ``False`` 且不重复启动（热重载后跑两份是最常见的
        事故来源）。**必须在事件循环内调用**；没有运行中的循环时返回 ``False``，
        不抛异常——启动期（import / 模块级初始化）常常就在循环外。
        """
        if self.is_running:
            logger.debug("[periodic:%s] 已在运行，跳过启动", self._name)
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("[periodic:%s] 无运行中的事件循环，跳过启动", self._name)
            return False
        self._task = loop.create_task(self._loop(), name=f"periodic:{self._name}")
        logger.info(
            "[periodic:%s] 已启动（间隔 %.1fs，首次%s执行）",
            self._name,
            self._interval,
            "立即" if self._run_immediately else "延时",
        )
        return True

    def stop(self) -> None:
        """请求停止（不等待当前轮次结束）。"""
        task, self._task = self._task, None
        if task is None or task.done():
            return
        task.cancel()
        logger.info(
            "[periodic:%s] 已请求停止（已执行 %d 轮，失败 %d）",
            self._name,
            self._runs,
            self._failures,
        )

    async def join(self) -> None:
        """等待当前轮次真正结束（shutdown 需要强一致时用）。"""
        task = self._task
        if task is None:
            return
        try:
            await task
        except asyncio.CancelledError:
            pass

    # ── 内部 ──────────────────────────────────────────────────────────────

    async def _loop(self) -> None:
        if not self._run_immediately:
            await asyncio.sleep(self._interval)
        while True:
            await self._run_once()
            await asyncio.sleep(self._interval)

    async def _run_once(self) -> None:
        self._runs += 1
        try:
            if self._to_thread and not inspect.iscoroutinefunction(self._fn):
                # 阻塞型循环体必须离开事件循环：否则清理一开始，所有 HTTP 请求都超时
                await asyncio.to_thread(self._fn)
            else:
                result = self._fn()
                if inspect.isawaitable(result):
                    await result
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - 单次失败不打死循环
            self._failures += 1
            logger.warning(
                "[periodic:%s] 第 %d 轮失败: %s",
                self._name,
                self._runs,
                e,
                exc_info=True,
            )
            if self._on_error is not None:
                try:
                    self._on_error(e)
                except Exception:  # noqa: BLE001, S110 - 错误钩子自身失败不影响循环
                    pass

    def __repr__(self) -> str:
        return (
            f"PeriodicTask(name={self._name!r}, interval={self._interval}, "
            f"running={self.is_running}, runs={self._runs})"
        )
