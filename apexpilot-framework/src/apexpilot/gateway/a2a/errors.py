"""A2A 的错误：分成「协议层」与「业务层」两族。

两族必须分开（规格判断点 7）：

- **协议层**（JSON-RPC 自带码）：这次调用本身不成立——参数类型错了、方法名拼错。
- **业务层**（``-32001..-32099`` 实现自定义区间）：调用成立，但对象不在 / 状态不允许。

混用的后果很具体：客户端没法区分「我参数写错了，改代码」与「这个任务过期了，
换一个 id 重试」——而这两件事的正确反应完全相反。
"""

from __future__ import annotations

__all__ = (
    "ERROR_INVALID_PART",
    "ERROR_INVALID_TRANSITION",
    "ERROR_TASK_NOT_CANCELABLE",
    "ERROR_TASK_NOT_FOUND",
    "ERROR_TASK_TERMINAL",
    "A2AError",
    "InvalidPartError",
    "InvalidTransitionError",
    "TaskNotCancelableError",
    "TaskNotFoundError",
    "TaskTerminalError",
)

#: 实现自定义错误码区间（JSON-RPC 2.0 保留给实现的是 -32000..-32099）。
ERROR_TASK_NOT_FOUND = -32001
ERROR_TASK_NOT_CANCELABLE = -32002
ERROR_TASK_TERMINAL = -32003
ERROR_INVALID_PART = -32004
ERROR_INVALID_TRANSITION = -32005


class A2AError(Exception):
    """A2A 业务错误基类。每种错误带一个错误码，由服务端映射进 JSON-RPC 响应。"""

    code: int = -32000

    def __init__(self, message: str, *, data: object = None) -> None:
        self.data = data
        super().__init__(message)


class TaskNotFoundError(A2AError):
    """任务不存在（从未创建 / 被清理 / id 打错）。

    不是 ``-32602``：参数格式没问题，只是对象不在了。
    """

    code = ERROR_TASK_NOT_FOUND


class TaskNotCancelableError(A2AError):
    """任务已在终态，取消没有意义。

    对已完成的取消返回成功，等于告诉客户端「你取消了一件已经结束的事」——
    它会据此假设结果不会再有，而结果其实早就在那里。
    """

    code = ERROR_TASK_NOT_CANCELABLE


class TaskTerminalError(A2AError):
    """任务已到终态，不能再改状态。

    客户端拿到终态就停止轮询并渲染结果；之后再变，用户看到的是
    「已经完成的任务又动了」。
    """

    code = ERROR_TASK_TERMINAL


class InvalidTransitionError(A2AError):
    """状态迁移不在允许表里（例如 ``submitted → input-required``）。

    不做「就近纠正」：默默改成 ``working`` 会让排查时看到的轨迹与真实发生的事不一致。
    """

    code = ERROR_INVALID_TRANSITION


class InvalidPartError(A2AError):
    """Part 形状不合法（未知 kind、text 为空、file 既无 uri 也无 data）。"""

    code = ERROR_INVALID_PART
