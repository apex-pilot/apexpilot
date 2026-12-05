"""任务的存储。

同 ``agentkit/replay`` 的 ``TapeStore``：协议 + 默认内存实现。宿主接数据库/对象存储时
照下面三个方法的契约实现即可。

**内存实现重启即空**，这是要写进文档的事实——A2A 客户端拿到一个 ``task_id`` 之后
可能隔很久才来 ``tasks/get``，内存实现撑不过重启；生产必须换持久实现。
"""

from __future__ import annotations

import threading
from typing import Protocol, runtime_checkable

from .models import Task

__all__ = ("MemoryTaskStore", "TaskStore")


@runtime_checkable
class TaskStore(Protocol):
    """任务存储协议。"""

    def put(self, task: Task) -> None: ...

    def get(self, task_id: str) -> Task | None: ...

    def list_by_context(self, context_id: str) -> tuple[Task, ...]: ...

    def list_all(self) -> tuple[Task, ...]: ...

    def __len__(self) -> int: ...


class MemoryTaskStore:
    """进程内存储。测试与 demo 用；重启即空。"""

    __slots__ = ("_lock", "_tasks")

    def __init__(self) -> None:
        self._tasks: dict[str, Task] = {}
        self._lock = threading.Lock()

    def put(self, task: Task) -> None:
        with self._lock:
            self._tasks[task.id] = task

    def get(self, task_id: str) -> Task | None:
        with self._lock:
            return self._tasks.get(task_id)

    def list_by_context(self, context_id: str) -> tuple[Task, ...]:
        with self._lock:
            return tuple(task for task in self._tasks.values() if task.context_id == context_id)

    def list_all(self) -> tuple[Task, ...]:
        """全部任务（按 id 排序）。面板观测与排障要看得到全量。"""
        with self._lock:
            return tuple(self._tasks[key] for key in sorted(self._tasks))

    def __len__(self) -> int:
        with self._lock:
            return len(self._tasks)
