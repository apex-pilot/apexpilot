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

from typing import Any, Mapping, Protocol, runtime_checkable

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
