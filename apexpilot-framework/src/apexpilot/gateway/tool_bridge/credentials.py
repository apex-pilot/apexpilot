"""凭证来源。

**凭证不进 ``HttpToolSpec``** 是硬约束，不是风格偏好：spec 会被序列化、打日志、
写进检查点、在调试时回显给模型。把 token 放进去，等于在这四个地方各泄露一次。

所以 spec 只描述「要调什么」，凭证由 ``CredentialProvider`` 在发请求前现取。
"""

from __future__ import annotations

from typing import Mapping, Protocol, runtime_checkable

__all__ = ("CredentialProvider", "StaticCredentials")


@runtime_checkable
class CredentialProvider(Protocol):
    """为一个工具提供请求头。

    抛任何异常都会被桥包装成 ``credential:`` 前缀——凭证问题不该看起来像网络问题。
    """

    def headers_for(self, tool_id: str) -> Mapping[str, str]: ...


class StaticCredentials:
    """固定头部。单租户与演示够用；多租户应换成按调用方查库的实现。

    ``per_tool`` 优先于全局 ``headers``，便于「大多数工具共用一个 key、个别工具另算」。
    """

    __slots__ = ("_headers", "_per_tool")

    def __init__(
        self,
        headers: Mapping[str, str] | None = None,
        *,
        per_tool: Mapping[str, Mapping[str, str]] | None = None,
    ) -> None:
        self._headers = dict(headers or {})
        self._per_tool = {key: dict(value) for key, value in (per_tool or {}).items()}

    def headers_for(self, tool_id: str) -> Mapping[str, str]:
        merged = dict(self._headers)
        merged.update(self._per_tool.get(tool_id, {}))
        return merged

    def __repr__(self) -> str:
        """不打印头部值——凭证出现在日志或异常里就是泄露。"""
        return (
            f"StaticCredentials(global={len(self._headers)} 项, "
            f"per_tool={sorted(self._per_tool)})"
        )
