"""节点控制信号：节点通过返回值告诉执行器「接下来怎么走」。

四类信号与它们的语义边界：

- :class:`Command` —— 跳过出边，直接去指定节点
- :class:`FanOut` —— **定义期**确定的并行分支
- :class:`SendBatch` —— **运行期**决定的并行分支
- :class:`NodeInterrupt` —— 主动暂停，等外部输入

``FanOut`` 与 ``SendBatch`` 的分支数量来源不同，但执行内核相同（都归一成
``[(target, arg), ...]``）。失败策略也共用同一套取值。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Mapping

__all__ = (
    "OnBranchError",
    "NodeInterrupt",
    "Command",
    "FanOut",
    "Send",
    "SendBatch",
    "ON_BRANCH_ERROR_CHOICES",
)

#: 并发分支的失败策略。
#:
#: - ``fail_fast``（默认）：第一个错误即抛出，其余分支结果丢弃——**但它们会跑完**
#: - ``collect``：等全部完成，一次抛出全部失败
#: - ``best_effort``：成功的照常归并，失败逐分支上报，状态为 ``done_with_errors``
#:
#: 注意：Python 线程池无法中断运行中的任务，因此 ``fail_fast`` 的真实语义是
#: 「停止等待」而不是「立刻停止」。见 ``docs/实施/P2-T15-spike3并发失败策略.md``。
OnBranchError = Literal["fail_fast", "collect", "best_effort"]

ON_BRANCH_ERROR_CHOICES: tuple[str, ...] = ("fail_fast", "collect", "best_effort")


class NodeInterrupt(Exception):
    """节点主动暂停，等待外部输入（审批 / 补参数）。

    恢复语义：**节点会被从头重新执行**。因此节点在 ``raise`` 之前产生的副作用
    会重复发生——这是范式约束，不是实现缺陷。把副作用放在 ``raise`` 之后，
    或用幂等键包住。
    """

    def __init__(self, request: str, payload: Mapping[str, Any] | None = None) -> None:
        super().__init__(request)
        self.request = request
        self.payload = dict(payload or {})


def _check_strategy(value: str) -> None:
    if value not in ON_BRANCH_ERROR_CHOICES:
        raise ValueError(f"on_branch_error 只能是 {ON_BRANCH_ERROR_CHOICES} 之一，当前为 {value!r}")


@dataclass(frozen=True)
class Command:
    """显式跳转：跳过出边，直接去 ``goto``。"""

    goto: str
    update: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FanOut:
    """静态并行分支：目标在**定义期**就固定。"""

    targets: tuple[str, ...]
    on_branch_error: OnBranchError = "fail_fast"

    def __post_init__(self) -> None:
        object.__setattr__(self, "targets", tuple(self.targets))
        _check_strategy(self.on_branch_error)


@dataclass(frozen=True)
class Send:
    """动态分支的一条：用 ``arg`` 补充状态后执行 ``target``。"""

    target: str
    arg: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SendBatch:
    """动态扇出：分支数量在**运行期**决定。"""

    sends: tuple[Send, ...]
    on_branch_error: OnBranchError = "fail_fast"

    def __post_init__(self) -> None:
        object.__setattr__(self, "sends", tuple(self.sends))
        _check_strategy(self.on_branch_error)
