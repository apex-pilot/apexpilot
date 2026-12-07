"""把 MCP server 的工具包成 ``ToolSpec``。

Agent 那边不需要知道工具来自 MCP——工具就是工具（``ainvoke`` + schema）。工具 id 用
``mcp:<server>.<tool>``，与 §6 已经定下的命名空间约定一致，``split_tool_id`` 直接认。

**工具快照**：这里只在调用一次时去 ``tools/list``。不要每轮重新取——工具集在运行期
基本不变，而重新取会让「模型看到的工具」随会话漂移，属于最难查的那类问题。
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Optional, Sequence

from ..tool import ToolSpec
from .client import MCPClient

__all__ = ("mcp_tools",)

#: 工具名里不允许出现的字符（会破坏 ``mcp:<server>.<tool>`` 的形态）
_ILLEGAL = re.compile(r"[.:\s/]+")


def _safe_name(raw: str) -> str:
    """把远端工具名洗成合法片段：MCP 不限制字符，但我们的 id 形态限制。"""
    cleaned = _ILLEGAL.sub("_", str(raw)).strip("_")
    return cleaned or "tool"


def _schema_of(definition: Mapping[str, Any]) -> dict[str, Any]:
    schema = definition.get("inputSchema") or definition.get("input_schema") or {}
    if not isinstance(schema, Mapping) or schema.get("type") != "object":
        # 不是对象 schema 就没法当工具参数；给一个空对象比让 Agent 构造非法参数好
        return {"type": "object", "properties": {}}
    return dict(schema)


async def mcp_tools(
    client: MCPClient,
    *,
    only: Optional[Sequence[str]] = None,
) -> tuple[ToolSpec, ...]:
    """取一次工具清单并包装成 ``ToolSpec``。

    :param only: 只包装这些远端工具名（白名单）；``None`` 表示全部
    """
    definitions = await client.list_tools()
    allowed = set(only) if only is not None else None
    specs: list[ToolSpec] = []
    for definition in definitions:
        remote = str(definition["name"])
        if allowed is not None and remote not in allowed:
            continue
        tool_id = f"mcp:{client.name}.{_safe_name(remote)}"

        async def _invoke(_remote: str = remote, **arguments: Any) -> str:
            return await client.call_tool(_remote, arguments)

        specs.append(
            ToolSpec(
                id=tool_id,
                fn=_invoke,
                parameters=_schema_of(definition),
                description=str(definition.get("description") or ""),
            )
        )
    return tuple(specs)
