"""OpenAPI 的数据模型。

``OperationSpec`` 是**唯一**需要业务方写的东西：一个路由的摘要、标签、请求/响应
Schema、会报哪些错。文档本身（paths / components / security）由
:mod:`apexpilot.gateway.openapi.generator` 推导。

为什么不让业务方直接写 OpenAPI 片段：手写片段与真实路由是两份事实，
而它们**不会同时被改**。合并的后果是文档里躺着一个早已删掉的端点，
外部集成方照着它写代码，然后在联调时才发现。所以这里只收「语义」，
路径与方法从真实路由取。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping

__all__ = (
    "ChangeEntry",
    "ErrorDoc",
    "HTTP_METHODS",
    "OpenAPIInfo",
    "OperationRecord",
    "OperationSpec",
    "path_parameters",
)

#: 允许出现在文档里的方法。``HEAD`` / ``OPTIONS`` 不进文档：它们是基础设施行为，
#: 写进去只会让「有几个接口」这个数字虚高。
HTTP_METHODS: tuple[str, ...] = ("GET", "POST", "PUT", "PATCH", "DELETE")

_PARAM = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


@dataclass(frozen=True)
class ErrorDoc:
    """一个错误响应。``status`` + ``code`` 是机器可读的部分，``description`` 给人看。"""

    status: int
    code: str
    description: str = ""


@dataclass(frozen=True)
class OperationSpec:
    """一个路由的对外描述。

    :param secured: 是否需要认证。默认 ``True``——默认公开的文档会把「忘了加认证的
        内部接口」当成公开接口告诉所有人，顺序反了。
    """

    method: str
    path: str
    summary: str
    description: str = ""
    operation_id: str = ""
    tags: tuple[str, ...] = ()
    request_schema: Mapping[str, Any] | None = None
    response_schema: Mapping[str, Any] | None = None
    errors: tuple[ErrorDoc, ...] = ()
    deprecated: bool = False
    secured: bool = True

    def __post_init__(self) -> None:
        method = (self.method or "").strip().upper()
        if method not in HTTP_METHODS:
            raise ValueError(f"method 必须是 {HTTP_METHODS} 之一，当前为 {self.method!r}")
        object.__setattr__(self, "method", method)
        if not isinstance(self.path, str) or not self.path.startswith("/"):
            raise ValueError(f"path 必须以 / 开头，当前为 {self.path!r}")
        if "?" in self.path:
            raise ValueError(f"path 不能带查询串（查询参数请写进 request 说明）：{self.path!r}")
        if not isinstance(self.summary, str) or not self.summary.strip():
            raise ValueError(f"{method} {self.path} 必须有 summary")
        object.__setattr__(self, "tags", tuple(self.tags))
        object.__setattr__(self, "errors", tuple(self.errors))

    @property
    def key(self) -> tuple[str, str]:
        return (self.method, self.path)

    @property
    def parameters(self) -> tuple[str, ...]:
        """路径参数名，按出现顺序去重。"""
        return path_parameters(self.path)


@dataclass(frozen=True)
class OperationRecord:
    """注册表里的一条记录：描述 + 它是第几版注册进来的。"""

    spec: OperationSpec
    version: int
    registered_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "method": self.spec.method,
            "path": self.spec.path,
            "summary": self.spec.summary,
            "tags": list(self.spec.tags),
            "secured": self.spec.secured,
            "deprecated": self.spec.deprecated,
            "version": self.version,
            "registered_at": self.registered_at,
        }


@dataclass(frozen=True)
class ChangeEntry:
    """一次变更的审计记录。管理端「谁在什么时候改了文档」读它。"""

    action: str
    method: str
    path: str
    version: int
    at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "method": self.method,
            "path": self.path,
            "version": self.version,
            "at": self.at,
        }


@dataclass(frozen=True)
class OpenAPIInfo:
    """文档级元信息。``version`` 是**接口版本**，不是 SDK 版本。"""

    title: str = "ApexPilot API"
    version: str = "0.1.0"
    description: str = ""
    servers: tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"title": self.title, "version": self.version}
        if self.description:
            data["description"] = self.description
        return data


def path_parameters(path: str) -> tuple[str, ...]:
    """抽出 ``{id}`` 形式的参数名，按出现顺序去重。

    重复参数在 OpenAPI 里是非法的（同一路径不能声明两次同名参数），
    这里先去重，让生成器拿到的永远是干净集合。
    """
    seen: dict[str, None] = {}
    for match in _PARAM.finditer(path):
        seen.setdefault(match.group(1), None)
    return tuple(seen)
