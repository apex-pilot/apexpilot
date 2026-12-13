"""``kernel.workqueue``：可调上限信号量、优先级队列、多队列组。

锁的都是「运行期改并发」和「同优先级不炸 TypeError」这两件在标准库里做不成的事。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from apexpilot.kernel.workqueue import (
    PriorityTaskQueue,
    QueueGroup,
    ResizableSemaphore,
)

# ── ResizableSemaphore ─────────────────────────────────────────────────────

async def test_semaphore_caps_concurrency():
    sem = ResizableSemaphore(limit=2)
    peak = 0
    current = 0

    async def worker():
        nonlocal peak, current
        async with sem:
            current += 1
            peak = max(peak, current)
            await asyncio.sleep(0.01)
            current -= 1

    await asyncio.gather(*(worker() for _ in range(6)))
    assert peak == 2
    assert sem.in_flight == 0


async def test_semaphore_expand_releases_waiter_immediately():
    sem = ResizableSemaphore(limit=1)
    await sem.acquire()
    waiter = asyncio.create_task(sem.acquire())
    await asyncio.sleep(0.01)
    assert not waiter.done()

    assert await sem.set_limit(2) is True
    await asyncio.wait_for(waiter, timeout=1.0)  # 扩容立刻放行
    assert sem.in_flight == 2


async def test_semaphore_shrink_does_not_interrupt_in_flight():
    sem = ResizableSemaphore(limit=3)
    for _ in range(3):
        await sem.acquire()

    assert await sem.set_limit(1) is True
    assert sem.in_flight == 3  # 在途任务不被抽掉
    waiters = {asyncio.create_task(sem.acquire()) for _ in range(2)}
    await asyncio.sleep(0.01)
    assert all(not task.done() for task in waiters)

    await sem.release()
    await sem.release()
    await asyncio.sleep(0.01)
    assert all(not task.done() for task in waiters)  # 仍在上限之上
    await sem.release()
    done, pending = await asyncio.wait(waiters, timeout=1.0)
    assert len(done) == 1  # 降到新上限以下才陆续放行
    for task in pending:
        task.cancel()


async def test_semaphore_set_same_limit_reports_no_change():
    sem = ResizableSemaphore(limit=2)
    assert await sem.set_limit(2) is False


# ── PriorityTaskQueue ──────────────────────────────────────────────────────

@dataclass
class Job:
    name: str
    priority: int = 0


async def test_priority_order_and_fifo_within_same_priority():
    queue = PriorityTaskQueue()
    for job in (Job("low", 1), Job("high", 9), Job("mid-a", 5), Job("mid-b", 5)):
        await queue.put(job)

    order = [(await queue.get()).name for _ in range(4)]
    assert order == ["high", "mid-a", "mid-b", "low"]


async def test_get_blocks_until_put():
    queue = PriorityTaskQueue()
    getter = asyncio.create_task(queue.get())
    await asyncio.sleep(0.01)
    assert not getter.done()
    await queue.put(Job("x"))
    assert (await asyncio.wait_for(getter, timeout=1.0)).name == "x"


async def test_maxsize_blocks_put_until_get():
    queue = PriorityTaskQueue(maxsize=1)
    await queue.put(Job("a"))
    assert queue.full() is True
    putter = asyncio.create_task(queue.put(Job("b")))
    await asyncio.sleep(0.01)
    assert not putter.done()
    await queue.get()
    await asyncio.wait_for(putter, timeout=1.0)
    assert queue.qsize() == 1


async def test_join_waits_for_task_done():
    queue = PriorityTaskQueue()
    await queue.put(Job("a"))
    joiner = asyncio.create_task(queue.join())
    await asyncio.sleep(0.01)
    assert not joiner.done()
    await queue.get()
    queue.task_done()
    await asyncio.wait_for(joiner, timeout=1.0)


async def test_item_without_priority_is_zero():
    queue = PriorityTaskQueue()
    await queue.put("plain-string")
    assert await queue.get() == "plain-string"


# ── QueueGroup ─────────────────────────────────────────────────────────────

async def test_group_isolates_queues_and_reports_added():
    added: list[str] = []
    group = QueueGroup({"render": 2})
    group.on_queue_added = added.append

    await group.put(Job("a"), queue_name="render")
    await group.put(Job("b"), queue_name="render")
    assert group.qsize("render") == 2
    assert group.qsize("default") == 0
    assert added == ["render", "default"]

    assert (await group.get("render")).name == "a"
    assert group.get_concurrency("render") == 2
    assert group.get_concurrency("other") == 1


async def test_group_concurrency_and_removal():
    group = QueueGroup()
    group.set_concurrency("run:1", 3)
    assert group.get_concurrency("run:1") == 3
    group.get_queue("run:1")
    assert group.remove_queue("run:1") is True
    assert group.remove_queue("run:1") is False
    assert group.get_concurrency("run:1") == 1  # 配置一起回收


def test_group_queue_names_defaults_to_default():
    assert QueueGroup().queue_names() == ["default"]


def test_group_callback_failure_does_not_break_get_queue():
    group = QueueGroup()

    def boom(name: str) -> None:
        raise RuntimeError("消费者起不来")

    group.on_queue_added = boom
    queue = group.get_queue("x")  # 不抛
    assert queue is not None


async def test_semaphore_clamps_out_of_range_limits():
    """上限小于 1 会被夹到 1：0 并发等于永久卡死，不是合法配置。"""
    sem = ResizableSemaphore(limit=0)
    assert sem.limit == 1
    assert await sem.set_limit(-5) is False  # 夹到 1 与当前值相同 → 无变化
    assert sem.limit == 1
