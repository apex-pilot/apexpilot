"""应用编排的错误。

复用内核的 ``ApexPilotError``：使用者捕获编排错误时，不该关心
「这是内核抛的还是模块抛的」。
"""

from __future__ import annotations

from apexpilot.kernel import ApexPilotError

__all__ = (
    "AppError",
    "DuplicateAgentError",
    "InvalidNodeConfigError",
    "UnknownAgentError",
)


class AppError(ApexPilotError):
    """编排层错误基类。

    ``node_id`` / ``path`` 由 :meth:`App.run` 在解包 engine 的包装异常时补上——
    engine 会把节点异常统一包成 ``NodeExecutionError``，而使用者想捕获的是
    「哪个 agent 没注册」这种语义错误，不是「第 3 个节点失败了」这种定位错误。
    """

    def __init__(
        self, message: str, *, node_id: str = "", path: tuple[str, ...] = ()
    ) -> None:
        super().__init__(message)
        self.node_id = node_id
        self.path = path


class UnknownAgentError(AppError, LookupError):
    """节点引用的 agent 名不在注册表里。"""

    def __init__(self, name: str, known: tuple[str, ...] = ()) -> None:
        hint = f"；已注册：{list(known)}" if known else "；注册表为空"
        super().__init__(f"agent {name!r} 未注册{hint}")
        self.name = name


class DuplicateAgentError(AppError, ValueError):
    """同名 agent 重复注册。后注册的不会静默覆盖先注册的。"""

    def __init__(self, name: str) -> None:
        super().__init__(f"agent {name!r} 已注册，不能重复注册")
        self.name = name


class InvalidNodeConfigError(AppError, ValueError):
    """节点 config 缺字段或类型不对。

    在**节点执行时**才发现的 config 错误，会把问题推到第一次真实调用；
    能提前校验的一律提前。
    """
