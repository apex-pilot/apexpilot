"""异步工作队列三件：可调上限的信号量、优先级队列、多队列组。

这三件解决的是同一种现场问题——**同进程里有一批任务要跑，并发与顺序都要能在
运行期调**。标准库给的两件都不够用：

- ``asyncio.Semaphore`` 建好之后上限就是死的。而「设置页保存 → 对进行中的运行
  立即生效」是真实需求：扩容要立刻放行等待者，缩容又不能打断在途任务（中断一个
  正在跑的模型调用只会让用户看到一次莫名其妙的失败）。
- ``asyncio.PriorityQueue`` 要求元素可比较。业务任务对象通常带 ``priority`` 字段
  却不是全序（同优先级之间不能比较），直接塞进去会抛
  ``TypeError: '<' not supported``——而且只在「同优先级两个任务同时入队」时抛，
  测试里很难复现。这里按 ``(-priority, 序号)`` 显式定序，同优先级严格 FIFO。

## 三者的分工

| 类 | 管什么 | 不管什么 |
|---|---|---|
| :class:`ResizableSemaphore` | 同时在跑多少个 | 排队顺序、任务从哪来 |
| :class:`PriorityTaskQueue` | 下一个跑哪个（按优先级） | 跑多少（并发靠信号量） |
| :class:`QueueGroup` | 按名字分多条队，各自的并发配置 | 任务依赖（DAG 编排归调用方） |

## 缩容为什么不打断在途任务

内部记的是**已占用槽位数**而不是「剩余可用数」，所以改上限只是改一个比较阈值：
不需要退还/追缴槽位，也就不会出现「缩容后空闲槽位仍按旧上限放行」的漏洞。
缩容后等待者继续阻塞，直到在途任务自然结束、占用数降到新上限以下——渐进收敛，
不制造突然失败。
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import logging
from typing import Any, Callable, Dict, List, Optional

__all__ = (
    "PriorityTaskQueue",
    "QueueGroup",
    "ResizableSemaphore",
)

logger = logging.getLogger(__name__)


class ResizableSemaphore:
    """可运行期调整上限的信号量。

    ``limit`` 是「同时最多几个」；``in_flight`` 是当前占用数。改上限是协程
    （``asyncio.Condition.notify`` 必须持锁调用），调用方本来就该在事件循环里。
    """

    def __init__(self, limit: int = 1) -> None:
        self._limit = max(1, int(limit))
        self._in_flight = 0
        self._cond = asyncio.Condition()

    @property
    def limit(self) -> int:
        """当前并发上限。"""
        return self._limit

    @property
    def in_flight(self) -> int:
        """当前已占用的槽位数（正在执行的任务数）。"""
        return self._in_flight

    async def acquire(self) -> None:
        """占用一个槽位（达到上限则等待）。"""
        async with self._cond:
            while self._in_flight >= self._limit:
                await self._cond.wait()
            self._in_flight += 1

    async def release(self) -> None:
        """释放一个槽位并唤醒一个等待者。"""
        async with self._cond:
            self._in_flight = max(0, self._in_flight - 1)
            self._cond.notify()

    async def set_limit(self, limit: int) -> bool:
        """调整并发上限；返回是否真的发生了变化（供调用方决定是否记日志）。"""
        new_limit = max(1, int(limit))
        async with self._cond:
            if new_limit == self._limit:
                return False
            self._limit = new_limit
            # 扩容需要唤醒等待者重新判定；缩容时唤醒也无害（判定后继续等）
            self._cond.notify_all()
            return True

    async def __aenter__(self) -> "ResizableSemaphore":
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        await self.release()
        return False


class PriorityTaskQueue:
    """按 ``item.priority`` 排序的异步队列，接口与 ``asyncio.Queue`` 对齐。

    ``put/get/task_done/join/qsize/empty/full`` 的语义与标准库一致，所以既有的
    消费者代码不需要改。``priority`` 数值**越大越先执行**（与「紧急程度」直觉一致），
    同优先级按入队顺序 FIFO。

    ``maxsize=0`` 表示不限制；有上限时 ``put`` 会等待。
    """

    def __init__(self, maxsize: int = 0) -> None:
        self.maxsize = maxsize
        self._heap: List[tuple[int, int, Any]] = []  # (-priority, seq, item)
        self._seq = itertools.count()
        self._unfinished = 0
        self._finished = asyncio.Event()
        self._finished.set()
        self._cond = asyncio.Condition()

    # ── 视图 ──

    def qsize(self) -> int:
        """当前排队长度（不含正在执行的）。"""
        return len(self._heap)

    def empty(self) -> bool:
        return not self._heap

    def full(self) -> bool:
        return self.maxsize > 0 and len(self._heap) >= self.maxsize

    # ── 入队 / 出队 ──

    async def put(self, item: Any) -> None:
        """入队（按 ``item.priority`` 排序；没有该属性按 0 处理）。"""
        async with self._cond:
            while self.full():
                await self._cond.wait()
            priority = int(getattr(item, "priority", 0) or 0)
            heapq.heappush(self._heap, (-priority, next(self._seq), item))
            self._unfinished += 1
            self._finished.clear()
            self._cond.notify()

    async def get(self) -> Any:
        """出队（优先级最高的那个）。"""
        async with self._cond:
            while not self._heap:
                await self._cond.wait()
            _, _, item = heapq.heappop(self._heap)
            self._cond.notify()
            return item

    # ── 完成计数 ──

    def task_done(self) -> None:
        """标记一个已出队任务处理完毕（与 ``asyncio.Queue.task_done`` 一致）。"""
        self._unfinished = max(0, self._unfinished - 1)
        if self._unfinished == 0:
            self._finished.set()

    async def join(self) -> None:
        """等待队列里已出队的任务全部 ``task_done``。"""
        await self._finished.wait()


class QueueGroup:
    """多队列组：按名字分队列，各自带并发配置。

    - 每个名字一条独立的 :class:`PriorityTaskQueue`；
    - ``concurrency`` 是「名字 → 最大并行数」的表，运行期可改；
    - ``on_queue_added`` 在**新队列首次出现**时回调，让消费者立刻起协程，而不是
      等下一轮扫描（否则每条新队列的首个任务都要白等一个 tick，体感是「排队久」）。

    依赖关系（谁等谁）不在这里：那是 DAG 编排，属于调用方。
    """

    def __init__(self, concurrency: Optional[Dict[str, int]] = None) -> None:
        self._queues: Dict[str, PriorityTaskQueue] = {}
        self.concurrency: Dict[str, int] = dict(concurrency or {})
        #: 新队列创建回调（消费者注册）。异常在这里被吞掉：回调失败不能让取队列失败。
        self.on_queue_added: Optional[Callable[[str], None]] = None

    def get_queue(self, name: str = "default") -> PriorityTaskQueue:
        queue = self._queues.get(name)
        if queue is not None:
            return queue
        queue = PriorityTaskQueue()
        self._queues[name] = queue
        callback = self.on_queue_added
        if callback is not None:
            try:
                callback(name)
            except Exception as exc:  # noqa: BLE001 - 回调失败不能影响取队列
                logger.warning("[QueueGroup] on_queue_added 回调失败: %s", exc)
        return queue

    def qsize(self, name: str = "default") -> int:
        return self.get_queue(name).qsize()

    async def put(self, item: Any, queue_name: str = "default") -> None:
        await self.get_queue(queue_name).put(item)

    async def get(self, queue_name: str = "default") -> Any:
        return await self.get_queue(queue_name).get()

    def queues(self) -> Dict[str, PriorityTaskQueue]:
        return self._queues

    def queue_names(self) -> List[str]:
        """已注册队列名（空时返回 ``["default"]``，供消费者启动）。"""
        return list(self._queues.keys()) or ["default"]

    def set_concurrency(self, name: str, concurrency: int) -> None:
        self.concurrency[name] = max(1, int(concurrency))

    def get_concurrency(self, name: str, default: int = 1) -> int:
        return max(1, int(self.concurrency.get(name, default)))

    def remove_queue(self, name: str) -> bool:
        """移除队列及其并发配置；返回是否确实移除了。

        **不等待在途任务**：调用方负责保证此刻该队列的任务均已终态。消费者的
        协程回收由它自己感知队列消失后处理。
        """
        existed = name in self._queues
        self._queues.pop(name, None)
        self.concurrency.pop(name, None)
        return existed
