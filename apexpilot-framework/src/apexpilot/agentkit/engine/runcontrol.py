"""执行取消（Q-19）：协作式、跨进程、幂等。

与 ``approval`` 的 interrupt 是**两件不同的事**，混在一起会把语义搞坏：

======  ==================  ==========================  ==========================
概念    含义                状态                        恢复
======  ==================  ==========================  ==========================
interrupt  停下来**等人**     ``pending`` → ``resumed``  可以，且应当恢复
cancel     停下来**不留**     ``running`` → ``cancelling`` → ``cancelled``  不恢复
======  ==================  ==========================  ==========================

三条不可省的约束，每条都对应一种线上事故：

1. **协作式**：只在节点边界与节点内显式 :func:`check_cancelled` 处停。Python 线程不能
   被安全中断，强杀（``thread.interrupt_main`` / 杀进程）会留下半个节点的副作用——
   而"半个节点"比"晚一点停"难收拾得多。
2. **跨进程**：信号落在 :class:`RunControlStore` 里，执行方轮询。依赖同进程事件的话，
   多副本部署里"界面显示已取消，另一个 worker 还在跑"是必然，不是偶发。
3. **幂等**：重复取消返回**第一次**那个请求，不报错、不覆盖原因。用户连点两下、客户端
   超时重试都是正常操作，不该变成错误。

已发生的副作用**不回滚**：SDK 不知道一次外部调用能否补偿。取消时写一条 ``run.cancel``
审计事件（Q-25 的十个必发触发点之一），补偿决策交给宿主。
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Callable, Dict, Iterator, Mapping, Optional, Protocol, runtime_checkable

from ...kernel.errors import ApexPilotError

__all__ = (
    "CancelRequest",
    "MemoryRunControlStore",
    "RunCancelled",
    "RunControlError",
    "RunControlStore",
    "RunState",
    "cancel_scope",
    "check_cancelled",
    "current_cancel_request",
    "reset_cancel_scope",
    "set_cancel_scope",
)


class RunControlError(ApexPilotError):
    """取消控制本身的错误（run_id 非法、store 读写失败）。"""

    code = "run_control"

    def __init__(self, message: str) -> None:
        super().__init__(f"{self.code}: {message}")


class RunState(StrEnum):
    """一次执行的生命周期状态。

    ``cancelling`` 与 ``cancelled`` 分开：前者表示"请求已登记、执行方还没停"，后者表示
    "执行方确认停了"。合成一个的话，界面上的"取消中"和"已取消"就没法区分，而这恰恰是
    用户最需要看到的信息。
    """

    RUNNING = "running"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    FINISHED = "finished"


@dataclass(frozen=True)
class CancelRequest:
    """一条取消请求。落 store 之后就是跨进程的契约，形状要能 JSON 往返。"""

    run_id: str
    reason: str = ""
    requested_by: str = "system"
    requested_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        if not self.run_id or not str(self.run_id).strip():
            raise ValueError("CancelRequest.run_id 不能为空：定位不到要停哪一次执行")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "run_id": self.run_id,
            "reason": self.reason,
            "requested_by": self.requested_by,
            "requested_at": self.requested_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "CancelRequest":
        try:
            return cls(
                run_id=str(raw["run_id"]),
                reason=str(raw.get("reason") or ""),
                requested_by=str(raw.get("requested_by") or "system"),
                requested_at=float(raw.get("requested_at") or 0.0),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise RunControlError(f"取消请求无法解析：{type(exc).__name__}: {exc}") from exc


class RunCancelled(Exception):
    """节点内协作点抛出的信号。引擎捕获后转成 ``cancelled`` 结果，**不往上层抛**。

    它不是错误：用户点"取消"是正常操作。用异常是因为它是**控制流**——节点函数里最深
    的那一层需要一条能穿透所有中间帧的路径，返回值做不到这一点。
    """

    def __init__(self, request: CancelRequest) -> None:
        self.request = request
        super().__init__(f"执行 {request.run_id} 已取消：{request.reason or '未说明原因'}")


@runtime_checkable
class RunControlStore(Protocol):
    """取消信号的落点。跨进程实现（Redis / 关系库）要保证**读得到别的进程写的值**。"""

    def request_cancel(
        self, run_id: str, *, reason: str = "", requested_by: str = "system"
    ) -> CancelRequest:
        """登记取消。**幂等**：已存在时原样返回第一次那条。"""

    def cancel_request(self, run_id: str) -> Optional[CancelRequest]:
        """读取消请求；没有则 ``None``。"""

    def set_state(self, run_id: str, state: RunState) -> None: ...

    def state(self, run_id: str) -> Optional[RunState]: ...

    def clear(self, run_id: str) -> None:
        """清掉某次执行的记录（执行结束且宿主确认后调用）。"""


class MemoryRunControlStore:
    """进程内实现。单副本够用；多副本必须换掉（见模块文档第 2 条）。"""

    __slots__ = ("_cancels", "_lock", "_states")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancels: Dict[str, CancelRequest] = {}
        self._states: Dict[str, RunState] = {}

    def request_cancel(
        self, run_id: str, *, reason: str = "", requested_by: str = "system"
    ) -> CancelRequest:
        if not run_id or not str(run_id).strip():
            raise RunControlError("run_id 不能为空")
        with self._lock:
            existing = self._cancels.get(run_id)
            if existing is not None:
                # 第一次的原因说了算：后来的重复取消不该改写"为什么停的"
                return existing
            request = CancelRequest(
                run_id=str(run_id), reason=reason, requested_by=requested_by
            )
            self._cancels[request.run_id] = request
            self._states[request.run_id] = RunState.CANCELLING
            return request

    def cancel_request(self, run_id: str) -> Optional[CancelRequest]:
        with self._lock:
            return self._cancels.get(str(run_id))

    def set_state(self, run_id: str, state: RunState) -> None:
        with self._lock:
            self._states[str(run_id)] = state

    def state(self, run_id: str) -> Optional[RunState]:
        with self._lock:
            return self._states.get(str(run_id))

    def clear(self, run_id: str) -> None:
        with self._lock:
            self._cancels.pop(str(run_id), None)
            self._states.pop(str(run_id), None)


# ---------------------------------------------------------------- 节点内的协作点
#
# 上下文里放的是**查询函数**，不是取消请求的快照。
#
# 曾经用快照，结果是：节点开始之后才到达的取消，节点内的 check_cancelled() 看不到
# （它只看得见节点开始那一刻的状态），于是"点了取消但还在跑"成了必然。放查询函数
# 之后，每次 check 都真的问一次 store —— 这也正是跨进程语义要的：另一个进程刚写的
# 取消，下一次 check 就能看到。
#
# 代价是一次 store 读。所以调用点要选在**批次之间**（每次外部调用之间、每 N 条之间），
# 不要放在循环最内层逐项调用。
CancelProbe = Callable[[], Optional[CancelRequest]]
_CURRENT: ContextVar[Optional[CancelProbe]] = ContextVar("apexpilot_cancel", default=None)


def current_cancel_request() -> Optional[CancelRequest]:
    """当前执行是否已被取消（``None`` 表示没取消）。

    节点可以用它做"重活之前先看一眼"的提前退出；不想写分支就直接调
    :func:`check_cancelled`。
    """
    probe = _CURRENT.get()
    return probe() if probe is not None else None


def check_cancelled() -> None:
    """节点内的协作点：已请求取消就抛 :class:`RunCancelled`。

    长耗时节点**必须**在能停的地方调用它（每次外部调用之间、每批处理之间）。
    不调也不会被强杀——引擎只会在节点边界停，这是刻意的取舍：强杀会留下半个节点。
    """
    request = current_cancel_request()
    if request is not None:
        raise RunCancelled(request)


def set_cancel_scope(probe: Optional[CancelProbe]) -> Token[Optional[CancelProbe]]:
    """把取消查询函数放进当前上下文（引擎内部用）。"""
    return _CURRENT.set(probe)


def reset_cancel_scope(token: Token[Optional[CancelProbe]]) -> None:
    _CURRENT.reset(token)


@contextmanager
def cancel_scope(probe: Optional[CancelProbe]) -> Iterator[None]:
    """手工包裹一段可能被取消的逻辑（宿主自己写循环时用得上）。"""
    token = set_cancel_scope(probe)
    try:
        yield
    finally:
        reset_cancel_scope(token)
