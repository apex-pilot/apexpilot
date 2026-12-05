"""执行器错误：全部携带位置信息，便于对着图配置定位。

设计原则与 kernel 一致：**配置类错误一律显式报错，不做尽力而为**。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - 仅用于类型标注
    pass

__all__ = (
    "EngineError",
    "GraphNotRunnableError",
    "UnknownNodeTypeError",
    "NodeVersionError",
    "UnknownRouterError",
    "NodeExecutionError",
    "NoRouteError",
    "LoopDetectedError",
)


class EngineError(Exception):
    """执行与装配阶段所有错误的基类。"""


class GraphNotRunnableError(EngineError):
    """图在装配期就不该被接受——继续执行只会把问题推到运行期。"""


class UnknownNodeTypeError(GraphNotRunnableError):
    def __init__(self, node_id: str, node_type: str, known: tuple[str, ...]) -> None:
        super().__init__(
            f"节点 {node_id!r} 的类型 {node_type!r} 没有注册实现"
            f"（已注册：{', '.join(sorted(known)) or '无'}）"
        )
        self.node_id = node_id
        self.node_type = node_type


class NodeVersionError(GraphNotRunnableError):
    """图要的 config 版本，provider 没声明支持（裁决 Q-09）。"""

    def __init__(
        self,
        node_id: str,
        node_type: str,
        wanted: int,
        supported: tuple[int, ...],
        provider: str,
    ) -> None:
        super().__init__(
            f"节点 {node_id!r} 要求 {node_type!r} 的 config 版本 v{wanted}，"
            f"但模块 {provider!r} 只声明支持 {supported}。"
            f"要么升级模块，要么把该节点降到已支持的版本。"
        )
        self.node_id = node_id
        self.node_type = node_type
        self.wanted = wanted
        self.supported = supported


class UnknownRouterError(GraphNotRunnableError):
    def __init__(self, router: str, known: tuple[str, ...]) -> None:
        super().__init__(
            f"边引用的路由函数 {router!r} 没有注册"
            f"（已注册：{', '.join(sorted(known)) or '无'}）。"
            "路由只能是宿主显式注册过的函数名，不能是表达式。"
        )
        self.router = router


class NodeExecutionError(EngineError):
    """节点执行失败。``branch`` 非空表示它发生在并发分支里。"""

    def __init__(
        self,
        node_id: str,
        path: tuple[str, ...],
        cause: BaseException,
        *,
        branch: str | None = None,
    ) -> None:
        where = f"分支 {branch!r} 的节点" if branch else "节点"
        super().__init__(
            f"{where} {node_id!r} 执行失败（路径 {' → '.join(path)}）："
            f"{type(cause).__name__}: {cause}"
        )
        self.node_id = node_id
        self.path = path
        self.cause = cause
        self.branch = branch


class NoRouteError(EngineError):
    def __init__(self, node_id: str, state_keys: tuple[str, ...]) -> None:
        super().__init__(
            f"节点 {node_id!r} 没有可走的出边（state 键：{sorted(state_keys)}）——"
            "路由函数全部为假且没有无条件兜底边"
        )
        self.node_id = node_id


class LoopDetectedError(EngineError):
    def __init__(self, node_id: str, path: tuple[str, ...], reason: str) -> None:
        tail = " → ".join(path[-6:])
        super().__init__(f"节点 {node_id!r} 触发环检测（{tail}）：{reason}")
        self.node_id = node_id
        self.path = path


class UnsupportedConfigError(GraphNotRunnableError):
    """节点 config 与声明的 schema 不符。"""

    def __init__(self, node_id: str, node_type: str, problems: tuple[str, ...]) -> None:
        detail = "；".join(problems)
        super().__init__(f"节点 {node_id!r}（{node_type!r}）的 config 不合法：{detail}")
        self.node_id = node_id
        self.node_type = node_type
        self.problems = problems


def describe(value: Any) -> str:  # pragma: no cover - 调试辅助
    return f"{type(value).__name__}({value!r})"
