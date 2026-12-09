"""执行期事件的生产侧契约。

引擎只负责回答「发生了什么」，不负责「存到哪、推给谁」。所以这里只有两样东西：

- 事件类型常量（契约的一部分，消费者按它分发）
- 一个极简回调 :class:`EventSink`

存储与推送由 :mod:`apexpilot.agentkit.stream` 实现。依赖方向固定为
``stream → engine``，引擎不 import stream，否则两个包互相依赖。

**为什么 offset 要从 sink 返回**：断线续推靠「某条 offset 之后」来定位，
而 offset 只有存储层在 append 时才知道。引擎拿到它才能写进检查点，
让「状态」与「事件位置」对上账（见 :class:`Checkpoint.event_offset`）。
"""

from __future__ import annotations

import contextvars
import logging
from contextlib import contextmanager
from typing import Any, Iterator, Mapping, Protocol, runtime_checkable

#: 一次执行开始
RUN_START = "run_start"
#: 节点即将执行
NODE_START = "node_start"
#: 节点执行完成（带 ``checkpoint_version``，是状态与事件的对账锚点）
NODE_END = "node_end"
#: 节点抛错（随后引擎仍按原语义抛 ``NodeExecutionError``）
NODE_ERROR = "node_error"
#: 进入并发扇出
FANOUT = "fanout"
#: 节点发起中断，执行挂起
INTERRUPT = "interrupt"

#: 执行被取消（Q-19）。与 ``interrupt`` 的区别：中断是**等人**，取消是**不留**。
CANCEL = "cancel"
#: 从审批结论恢复执行
RESUME = "resume"
#: 一次执行结束（含中断返回与正常结束）
RUN_END = "run_end"

#: 全部事件类型，消费方可按它做完整性校验
#:
#: 这是**引擎自己会发**的类型集合。业务方可以发自己的类型（``tool_started``、
#: ``llm_call`` 之类），它们由宿主的 sink 决定怎么存、怎么推 —— 引擎不校验、
#: 也不干预，见 :func:`emit`。
EVENT_TYPES = (
    RUN_START,
    NODE_START,
    NODE_END,
    NODE_ERROR,
    FANOUT,
    INTERRUPT,
    CANCEL,
    RESUME,
    RUN_END,
)


@runtime_checkable
class EventSink(Protocol):
    """事件出口。

    实现方要做三件事里的任意组合：落库、推给订阅者、什么都不做。
    **不得向调用方抛异常**——观察者的问题不该毁掉业务运行；引擎侧另有兜底。
    """

    def __call__(
        self,
        event_type: str,
        payload: Mapping[str, Any],
        checkpoint: Mapping[str, Any] | None = None,
    ) -> int:
        """接收一个事件。

        Args:
            event_type: :data:`EVENT_TYPES` 之一。
            payload: 事件内容，调用方不可假设它可修改（引擎可能复用同一份数据）。
            checkpoint: 非空时表示这条事件应与一个状态快照**原子**落库，
                形如 ``{"stack": [...], "state": {...}}``。实现方要么两者都写成功，
                要么都不写——只写一半会让「事件流」与「恢复点」错位。

        Returns:
            该事件在存储里的 offset；``-1`` 表示未存储。
        """
        ...  # pragma: no cover - 协议声明


_log = logging.getLogger(__name__)

#: 当前执行的事件出口。引擎在 ``run()`` 期间设置，节点与工具通过 :func:`emit`
#: 向它发事件。用 ContextVar 而不是往下传参数：节点函数签名是业务定的，
#: 「这次执行的事件往哪发」是执行环境事实，加参数要改所有节点与工具签名。
_current_sink: contextvars.ContextVar[EventSink | None] = contextvars.ContextVar(
    "apexpilot_event_sink", default=None
)


def current_event_sink() -> EventSink | None:
    """当前执行的 sink；不在执行上下文中时返回 ``None``。

    大多数调用方应该用 :func:`emit` —— 它已经处理好「没有 sink」与「sink 抛异常」。
    需要拿原始 sink（例如要给别的库透传）时才用它。
    """
    return _current_sink.get()


def emit(
    event_type: str,
    payload: Mapping[str, Any],
    checkpoint: Mapping[str, Any] | None = None,
) -> int:
    """向当前执行的 sink 发一条事件，返回 offset；没有 sink 时返回 ``-1``。

    节点与工具用它发**业务事件**（``tool_started`` / ``llm_call`` / ``view`` …）。
    事件类型不限于 :data:`EVENT_TYPES` —— 那是引擎自身会发的类型，业务事件由宿主
    的 sink 决定怎么处理。

    与引擎内部的 ``_emit`` 同一条兜底规则：**sink 故障不影响业务执行**，
    只记日志并返回 ``-1``。业务方调用它时不需要包 try。
    """
    sink = _current_sink.get()
    if sink is None:
        return -1
    try:
        return sink(event_type, payload, checkpoint)
    except Exception:  # noqa: BLE001 - 事件通道故障不得影响业务执行
        _log.warning("事件 sink 处理 %s 失败，已忽略", event_type, exc_info=True)
        return -1


def set_event_scope(sink: EventSink | None) -> contextvars.Token:
    """把 sink 放进当前上下文（引擎内部用）。返回 token 供 reset。"""
    return _current_sink.set(sink)


def reset_event_scope(token: contextvars.Token) -> None:
    _current_sink.reset(token)


@contextmanager
def event_scope(sink: EventSink | None) -> Iterator[None]:
    """把一段执行包在 sink 作用域内。

    引擎的 ``run()`` 用它；宿主自己跑循环（不经引擎）时也可以用它，
    这样循环里的节点/工具同样能 ``emit``。
    """
    token = set_event_scope(sink)
    try:
        yield
    finally:
        reset_event_scope(token)
