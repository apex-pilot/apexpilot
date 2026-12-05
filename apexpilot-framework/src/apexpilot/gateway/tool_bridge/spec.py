"""接口声明：一个 HTTP 接口怎么变成工具的入参。

设计要点是**参数位置必须显式声明**。常见做法是从 URL 模板和参数名「猜」位置
（在 query 里的放 query、看起来像 ID 的放 path），但猜错了不会报错，只会请求到
一个错误的地址然后返回 404——排查成本远高于构造时的一次校验。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping
from urllib.parse import urlparse

__all__ = ("HttpToolSpec",)

_PATH_TEMPLATE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

#: 工具 id 必须带命名空间（与 agentkit 的工具命名规则一致）。
_TOOL_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+$")


@dataclass(frozen=True)
class HttpToolSpec:
    """把一个 HTTP 接口声明成可注册的工具。

    ``parameters`` 是给模型看的 JSON Schema properties 片段，``required`` 是必填项。
    三组位置元组决定每个参数最终落在哪里：

    - path：从 ``url`` 的 ``{name}`` 模板自动解析，无需手写
    - query：拼到 query string
    - body：收进 JSON body
    """

    tool_id: str
    method: str
    url: str
    description: str = ""
    parameters: Mapping[str, Any] = field(default_factory=dict)
    required: tuple[str, ...] = ()
    query_params: tuple[str, ...] = ()
    body_params: tuple[str, ...] = ()
    timeout: float | None = None
    response_path: str | None = None
    """只把响应 JSON 的这个字段交给模型（支持 ``a.b`` 点路径），省 token。"""

    headers: Mapping[str, str] = field(default_factory=dict)
    """静态请求头。**不要放凭证**——凭证走 CredentialProvider。"""

    def __post_init__(self) -> None:
        if not isinstance(self.tool_id, str) or not _TOOL_ID.match(self.tool_id):
            raise ValueError(
                "tool_id 必须是带命名空间的标识（如 crm.get_customer），"
                f"当前为 {self.tool_id!r}"
            )

        object.__setattr__(self, "method", self.method.strip().upper())

        parsed = urlparse(self.url)
        if parsed.scheme not in ("http", "https"):
            raise ValueError(f"url 必须是 http/https，当前为 {self.url!r}")
        if not parsed.hostname:
            raise ValueError(f"url 里没有主机名：{self.url!r}")

        if self.timeout is not None and self.timeout <= 0:
            raise ValueError(f"timeout 必须为正数，当前为 {self.timeout!r}")

        # 声明了给模型、却不知道该放哪 —— 静默丢弃比报错危险得多
        placed = set(self.path_params) | set(self.query_params) | set(self.body_params)
        unplaced = sorted(set(self.parameters) - placed)
        if unplaced:
            raise ValueError(
                f"参数 {unplaced} 没有声明位置（path 模板 / query_params / body_params 三选一），"
                "不知道该放到请求的哪里"
            )

        for name in self.path_params:
            if name not in self.parameters:
                raise ValueError(
                    f"URL 模板里的 {{{name}}} 必须在 parameters 中声明，否则模型不知道要传它"
                )

        for name in (*self.query_params, *self.body_params):
            if name not in self.parameters:
                raise ValueError(f"{name!r} 声明在 query/body 位置，但没在 parameters 中定义")

        missing = sorted(set(self.required) - set(self.parameters))
        if missing:
            raise ValueError(f"required 里的 {missing} 没有在 parameters 中定义")

    @property
    def path_params(self) -> tuple[str, ...]:
        """从 URL 模板解析路径参数（去重保序）。手写容易和 URL 不一致，所以不让人写。"""
        return tuple(dict.fromkeys(_PATH_TEMPLATE.findall(self.url)))

    @property
    def host(self) -> str:
        return (urlparse(self.url).hostname or "").lower()

    def parameters_schema(self) -> dict[str, Any]:
        """给模型看的参数 Schema。"""
        return {
            "type": "object",
            "properties": {name: dict(schema) for name, schema in self.parameters.items()},
            "required": list(self.required),
            "additionalProperties": False,
        }
