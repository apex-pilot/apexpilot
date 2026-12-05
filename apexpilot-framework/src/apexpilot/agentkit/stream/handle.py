"""执行体：在**独立线程**里跑图，把过程写成事件。

独立线程是这个包最关键的设计决定。若执行由订阅者的迭代器驱动，客户端一断、
生成器被关闭，执行就停了——「断线不影响执行」根本无从谈起。所以这里的顺序是：

    启动执行 → 事件落库 → 订阅者按需读取

订阅者只是消费者，来去自由。
"""

from __future__ import annotations

import threading
import uuid
from typing import Any

from apexpilot.kernel.event import Event

from ..checkpoint import Checkpoint
from ..engine import Engine, RunResult
from .errors import StreamError
from .session import StreamSession
from .stores import ExecutionStore

__all__ = ("ExecutionHandle", "start")


class ExecutionHandle:
    """一次后台执行的句柄。

    订阅者全部断开也不影响它跑完；结果留在句柄上，随时可取。
    """

    def __init__(
        self,
        engine: Engine,
        state: dict[str, Any] | None,
        *,
        store: ExecutionStore,
        thread_id: str,
        run_id: str | None = None,
    ) -> None:
        self._engine = engine
        self._state = dict(state or {})
        self._store = store
        self._thread_id = thread_id
        self._run_id = run_id or uuid.uuid4().hex[:12]
        self._result: RunResult | None = None
        self._error: BaseException | None = None
        self._done = threading.Event()
        self._thread = threading.Thread(
            target=self._execute,
            name=f"apexpilot-run-{self._run_id}",
            daemon=True,
        )
        self._thread.start()

    # ---------------------------------------------------------------- 属性
    @property
    def thread_id(self) -> str:
        return self._thread_id

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def store(self) -> ExecutionStore:
        return self._store

    @property
    def done(self) -> bool:
        return self._done.is_set()

    # ---------------------------------------------------------------- 订阅
    def subscribe(
        self,
        last_event_id: str | int | None = None,
        *,
        batch_size: int = 64,
    ) -> StreamSession:
        """建立一个订阅。``last_event_id`` 为上次收到的最后一条 offset。"""
        return StreamSession(self, last_event_id, batch_size=batch_size)

    def read_since(self, offset: int, limit: int) -> Any:
        """供会话读取（对外暴露是为了让自定义会话也能复用同一套存储语义）。"""
        return self._store.read_since(self._thread_id, offset, limit)

    def wait_for_events(self, offset: int, timeout: float | None = None) -> bool:
        return self._store.wait_for_events(self._thread_id, offset, timeout)

    # ---------------------------------------------------------------- 结果
    def result(self, timeout: float | None = None) -> RunResult:
        """等执行结束并返回结果；执行里抛的异常原样抛出。"""
        if not self._done.wait(timeout):
            raise TimeoutError(f"执行 {self._run_id} 在 {timeout}s 内没有结束")
        if self._error is not None:
            raise self._error
        assert self._result is not None  # 正常结束一定写入了结果
        return self._result

    # ---------------------------------------------------------------- 内部
    def _execute(self) -> None:
        try:
            self._result = self._engine.run(self._state, on_event=self._sink)
        except BaseException as exc:  # noqa: BLE001 - 线程里必须兜住，否则异常静默消失
            self._error = exc
        finally:
            self._done.set()
            # 叫醒可能正阻塞等新事件的订阅者，让它们复查「是否已结束」，
            # 否则会各自挂到轮转超时才退出，看起来像卡死。
            self._store.wake(self._thread_id)

    def _sink(self, event_type: str, payload: Any, checkpoint: Any = None) -> int:
        """引擎的事件出口：没有快照就只存事件，有快照就与检查点原子提交。"""
        event = Event(type=event_type, payload=payload)
        if checkpoint is None:
            return self._store.append(self._thread_id, event)
        return self._store.commit_node(
            self._thread_id,
            event,
            Checkpoint(
                thread_id=self._thread_id,
                version=int(payload["checkpoint_version"]),
                stack=tuple(checkpoint["stack"]),
                state=dict(checkpoint["state"]),
            ),
        )


def start(
    engine: Engine,
    state: dict[str, Any] | None = None,
    *,
    store: ExecutionStore,
    thread_id: str | None = None,
    run_id: str | None = None,
) -> ExecutionHandle:
    """启动一次后台执行。

    Args:
        engine: 已装配好的执行器。**必须**开启 ``node_checkpoints``，否则引擎不会
            在节点边界给出状态快照，进程崩溃后就只能从头重跑。
        store: 事件存储。必须与 ``engine`` 用同一个 ``CheckpointStore``——
            不同源的话，「事件里的版本」与「检查点里的版本」会各走各的，
            恢复时对不上账。这里直接查出来挡掉，不靠注释提醒。
        thread_id: 执行线程标识，默认用 ``engine`` 上的。

    Raises:
        StreamError: 引擎没开节点级检查点，或 store 与引擎的检查点存储不同源。
    """
    if not engine.node_checkpoints:
        raise StreamError(
            "引擎未开启 node_checkpoints——没有节点级检查点，断线后只能从头重跑，"
            "事件流会在状态不一致的情况下继续推进。"
            "请用 Engine(..., node_checkpoints=True) 构造"
        )
    if store.checkpoints is not engine.checkpoints:
        raise StreamError(
            "store 与 engine 用的不是同一个 CheckpointStore：事件会写到一处、"
            "检查点写到另一处，恢复时版本必然对不上"
        )
    return ExecutionHandle(
        engine,
        state,
        store=store,
        thread_id=thread_id or engine.thread_id,
        run_id=run_id,
    )
