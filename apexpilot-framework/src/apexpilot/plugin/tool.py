"""``@tool`` 装饰器 —— 插件里把函数声明成 AI 可调用的工具

插件作者写法（两种都支持，带 ctx 时可以调网络）：

    from apexpilot_ext import tool, Ctx

    @tool(desc="查询 ERP 订单状态")
    async def query_erp_order(ctx: Ctx, order_id: str) -> dict:
        # 函数 docstring 里写 Google 风格的 Args: 段，参数说明会被补进 Schema
        r = await ctx.http.get(f"https://erp.example.com/api/orders/{order_id}")
        return r.json()

    @tool(desc="两数相加")
    def add(a: int, b: int) -> int:
        return a + b

装饰器只做三件事：校验名字、生成参数 Schema、登记到模块级注册表。
**不做任何权限判断** —— 权限与隔离由执行环境决定。

名字校验与 Schema 推导来自 :mod:`apexpilot.agentkit.tool` 的 ``build_plugin_tool``
—— 那是宿主内置工具用的同一份规则，插件工具因此与内置工具对模型呈现一致。
本模块额外做两件事：跳过被注入的 ``ctx`` 参数、把 docstring ``Args`` 段里的
参数说明补进 Schema（SDK 只推导结构，不读文档）。
"""

from __future__ import annotations

import inspect
import re
import typing
from typing import Any, Callable

from ..agentkit.tool import PluginToolDef, build_plugin_tool
from ..agentkit.tool import build_schema as _sdk_build_schema

#: 兼容旧名（宿主的容器内 runner 与存量代码按 ``ToolDef`` 引用）。
ToolDef = PluginToolDef

# 模块级注册表：runner 按名字取函数
TOOL_REGISTRY: dict[str, PluginToolDef] = {}


def _param_desc(fn: Callable[..., Any], name: str) -> str:
    """从 docstring 的 Args 段提取参数说明（Google 风格，取不到就返回空串）。"""
    doc = inspect.getdoc(fn) or ""
    m = re.search(rf"^\s*{re.escape(name)}\s*[:：]\s*(.+)$", doc, re.MULTILINE)
    return m.group(1).strip() if m else ""


def _hints(fn: Callable[..., Any]) -> dict[str, Any]:
    """取函数注解；解析失败按「无注解」处理（结构推导那边会再报一次明确的错）。"""
    try:
        return typing.get_type_hints(fn)
    except Exception:  # noqa: BLE001 - 注解解析失败不应阻断插件加载
        return {}


def _is_ctx_annotation(ann: Any) -> bool:
    """判断注解是否代表 Ctx（按名字匹配，避免把 context 模块拖进注解解析）。"""
    if ann is None:
        return False
    name = getattr(ann, "__name__", "") or str(ann)
    return name.endswith("Ctx")


def _injected_params(fn: Callable[..., Any]) -> tuple[str, ...]:
    """调用方注入、模型不应看到的参数名（``ctx``，或注解名以 ``Ctx`` 结尾的参数）。"""
    hints = _hints(fn)
    return tuple(
        name
        for name in inspect.signature(fn).parameters
        if name == "ctx" or _is_ctx_annotation(hints.get(name))
    )


def _apply_param_descriptions(fn: Callable[..., Any], schema: dict[str, Any]) -> None:
    """把 docstring ``Args`` 段里的参数说明补进 Schema（SDK 只推导结构，不读文档）。"""
    for name, prop in schema.get("properties", {}).items():
        desc = _param_desc(fn, name)
        if desc:
            prop["description"] = desc


def build_schema(fn: Callable[..., Any]) -> dict[str, Any]:
    """从函数签名生成 JSON Schema。

    结构（类型 / 必填 / 默认值 / 封闭性）由 ``agentkit.tool.build_schema`` 推导；
    本函数只剔除注入参数并补上 docstring 里的参数说明。
    """
    schema = _sdk_build_schema(fn, skip=_injected_params(fn))
    _apply_param_descriptions(fn, schema)
    return schema


def tool(
    desc: str,
    *,
    name: str | None = None,
    tags: list[str] | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """把函数登记为 AI 可调用的工具。

    参数:
        desc: 给模型看的工具描述（写清楚「做什么」和「什么时候用」）。
        name: 工具名，默认取函数名。
        tags: 可选标签，便于前端分组展示。
    """

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        tool_def = build_plugin_tool(
            fn,
            desc=desc,
            name=name,
            tags=tags or (),
            skip=_injected_params(fn),
        )
        if tool_def.name in TOOL_REGISTRY:
            raise ValueError(f"工具名重复: {tool_def.name}")
        _apply_param_descriptions(fn, tool_def.parameters)

        TOOL_REGISTRY[tool_def.name] = tool_def
        # 把契约挂回函数，便于本地调试时 introspection
        setattr(fn, "__ext_tool__", tool_def)
        return fn

    return decorator


__all__ = ["TOOL_REGISTRY", "ToolDef", "PluginToolDef", "build_schema", "tool"]
