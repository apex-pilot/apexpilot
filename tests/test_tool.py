"""工具层：Schema 生成的能力边界、参数校验严格度、调用封装。

这些测试守住的是「宁可构造期报错，不要生成半对的 Schema」：支持的类型逐条断言，
不支持的类型必须当场拒绝，校验错误必须自带定位信息。
"""

from __future__ import annotations

import asyncio
import enum
from dataclasses import dataclass
from typing import Any, Callable, Literal, Optional

import pytest

from apexpilot.agentkit import (
    ToolArgumentError,
    ToolError,
    ToolSpec,
    UnsupportedTypeError,
    build_schema,
    register_tools,
    tool,
    validate_arguments,
)
from apexpilot.kernel import ToolRegistry


class Color(enum.Enum):
    """调色板。"""

    RED = "red"
    BLUE = "blue"


@dataclass
class _Point:
    x: int
    y: int


def _spec(fn: Callable[..., Any], *, tool_id: str = "builtin.test", **kwargs: Any) -> ToolSpec:
    return ToolSpec.from_function(fn, id=tool_id, **kwargs)


# ----------------------------------------------------------------- Schema 生成
def test_schema_primitive_types() -> None:
    def f(a: str, b: int, c: float, d: bool) -> None: ...

    schema = build_schema(f)
    properties = schema["properties"]
    assert properties["a"] == {"type": "string"}
    assert properties["b"] == {"type": "integer"}
    assert properties["c"] == {"type": "number"}
    assert properties["d"] == {"type": "boolean"}
    assert schema["required"] == ["a", "b", "c", "d"]


def test_schema_declares_closed_object() -> None:
    """生成期就声明封闭，模型看到的契约与校验行为必须一致。"""

    def f(a: str) -> None: ...

    assert build_schema(f)["additionalProperties"] is False


def test_optional_is_not_required_and_nullable() -> None:
    def f(x: int | None) -> None: ...

    property_schema = build_schema(f)["properties"]["x"]
    assert property_schema["type"] == "integer"
    assert property_schema["x-nullable"] is True
    assert build_schema(f)["required"] == []


def test_default_value_is_exposed_and_not_required() -> None:
    def f(limit: int = 5) -> None: ...

    schema = build_schema(f)
    assert schema["properties"]["limit"] == {"type": "integer", "default": 5}
    assert schema["required"] == []


def test_literal_becomes_enum() -> None:
    def f(mode: Literal["fast", "slow"]) -> None: ...

    assert build_schema(f)["properties"]["mode"] == {
        "enum": ["fast", "slow"],
        "type": "string",
    }


def test_enum_class_becomes_enum_values() -> None:
    def f(color: Color) -> None: ...

    assert build_schema(f)["properties"]["color"]["enum"] == ["red", "blue"]


def test_list_items_schema() -> None:
    def f(tags: list[str]) -> None: ...

    assert build_schema(f)["properties"]["tags"] == {
        "type": "array",
        "items": {"type": "string"},
    }


def test_dict_values_schema() -> None:
    def f(weights: dict[str, float]) -> None: ...

    assert build_schema(f)["properties"]["weights"] == {
        "type": "object",
        "additionalProperties": {"type": "number"},
    }


def test_unannotated_parameter_accepts_anything() -> None:
    def f(x) -> None: ...

    assert build_schema(f)["properties"]["x"] == {}
    assert build_schema(f)["required"] == ["x"]


def test_skip_excludes_host_injected_params() -> None:
    """宿主注入的上下文参数（如插件工具的 ``ctx``）不进 Schema，模型看不到也不该传。"""

    def f(ctx, order_id: str, limit: int = 3) -> None: ...

    schema = build_schema(f, skip=("ctx",))
    assert set(schema["properties"]) == {"order_id", "limit"}
    assert schema["required"] == ["order_id"]


@pytest.mark.parametrize(
    "annotation",
    ["multi_union", "fixed_tuple", "int_key_dict", "dataclass", "var_args", "kwargs", "pos_only"],
)
def test_unsupported_annotations_raise(annotation: str) -> None:
    functions = {
        "multi_union": lambda: _f_union(),
        "fixed_tuple": lambda: _f_fixed_tuple(),
        "int_key_dict": lambda: _f_int_key_dict(),
        "dataclass": lambda: _f_dataclass(),
        "var_args": lambda: _f_var_args(),
        "kwargs": lambda: _f_kwargs(),
        "pos_only": lambda: _f_pos_only(),
    }
    with pytest.raises(UnsupportedTypeError):
        build_schema(functions[annotation]())


def _f_union() -> Callable[..., Any]:
    def f(x: int | str) -> None: ...

    return f


def _f_fixed_tuple() -> Callable[..., Any]:
    def f(x: tuple[int, str]) -> None: ...

    return f


def _f_int_key_dict() -> Callable[..., Any]:
    def f(x: dict[int, str]) -> None: ...

    return f


def _f_dataclass() -> Callable[..., Any]:
    def f(point: _Point) -> None: ...

    return f


def _f_var_args() -> Callable[..., Any]:
    def f(*args: int) -> None: ...

    return f


def _f_kwargs() -> Callable[..., Any]:
    def f(**kwargs: int) -> None: ...

    return f


def _f_pos_only() -> Callable[..., Any]:
    def f(x: int, /) -> None: ...

    return f


# ------------------------------------------------------------------- 参数校验
def _echo(name: str, limit: int = 5, tags: Optional[list[str]] = None) -> dict[str, Any]:
    """示例工具。"""
    return {"name": name, "limit": limit, "tags": tags}


def test_missing_required_reports_field() -> None:
    spec = _spec(_echo)
    with pytest.raises(ToolArgumentError) as excinfo:
        validate_arguments(spec, {})
    assert "缺少必需参数" in str(excinfo.value)


def test_type_mismatch_does_not_coerce() -> None:
    """`"5"` 传给 int 必须报错：隐式转换会让模型永远学不会正确类型。"""
    spec = _spec(_echo)
    with pytest.raises(ToolArgumentError) as excinfo:
        validate_arguments(spec, {"name": "a", "limit": "5"})
    message = str(excinfo.value)
    assert "期望 integer" in message
    assert "（str）" in message


def test_bool_is_not_an_integer() -> None:
    spec = _spec(_echo)
    with pytest.raises(ToolArgumentError):
        validate_arguments(spec, {"name": "a", "limit": True})


def test_unknown_argument_rejected_in_strict_mode() -> None:
    spec = _spec(_echo)
    with pytest.raises(ToolArgumentError) as excinfo:
        validate_arguments(spec, {"name": "a", "limt": 5})
    message = str(excinfo.value)
    assert "未知参数 limt" in message
    assert "可用参数" in message


def test_unknown_argument_dropped_when_not_strict() -> None:
    spec = _spec(_echo, strict=False)
    cleaned = validate_arguments(spec, {"name": "a", "limt": 5})
    assert cleaned == {"name": "a"}
    # 宽容只针对未知参数，类型校验绝不放松
    with pytest.raises(ToolArgumentError):
        validate_arguments(spec, {"name": "a", "limit": "5"})


def test_enum_out_of_range_lists_allowed_values() -> None:
    def f(color: Color) -> None: ...

    spec = _spec(f)
    with pytest.raises(ToolArgumentError) as excinfo:
        validate_arguments(spec, {"color": "green"})
    assert "'red'" in str(excinfo.value)


def test_array_item_error_carries_index() -> None:
    spec = _spec(_echo)
    with pytest.raises(ToolArgumentError) as excinfo:
        validate_arguments(spec, {"name": "a", "tags": ["ok", 3]})
    assert "tags[1]" in str(excinfo.value)


def test_optional_accepts_none() -> None:
    spec = _spec(_echo)
    assert validate_arguments(spec, {"name": "a", "tags": None})["tags"] is None


def test_non_optional_rejects_none() -> None:
    def f(name: str) -> None: ...

    spec = _spec(f)
    with pytest.raises(ToolArgumentError) as excinfo:
        validate_arguments(spec, {"name": None})
    assert "不允许为 null" in str(excinfo.value)


def test_error_message_carries_tool_id_and_paths() -> None:
    """四段式：工具 id / 字段路径 / 期望 / 实际，缺一段就得让人去翻源码。"""
    spec = _spec(_echo, tool_id="plugin:acme.crm.lookup")
    with pytest.raises(ToolArgumentError) as excinfo:
        validate_arguments(spec, {"name": "a", "limit": "5", "limt": 1})
    message = str(excinfo.value)
    assert "plugin:acme.crm.lookup" in message
    assert "字段 limit" in message
    assert "未知参数 limt" in message


def test_non_mapping_arguments_rejected() -> None:
    spec = _spec(_echo)
    with pytest.raises(ToolArgumentError):
        validate_arguments(spec, ["name"])  # type: ignore[arg-type]


# ------------------------------------------------------------------- 调用封装
async def test_invoke_sync_function() -> None:
    spec = _spec(_echo)
    result = await spec.ainvoke({"name": "a"}, tool_call_id="c1")
    assert result.ok
    assert result.value == {"name": "a", "limit": 5, "tags": None}
    assert result.tool_call_id == "c1"


async def test_invoke_async_function() -> None:
    async def add(a: int, b: int) -> int:
        return a + b

    result = await _spec(add).ainvoke({"a": 1, "b": 2})
    assert result.ok
    assert result.value == 3


async def test_invoke_captures_exception_as_result() -> None:
    """工具失败是正常业务结果，不能让异常穿透整条执行链。"""

    def boom() -> None:
        raise ValueError("后端不认这个参数")

    result = await _spec(boom).ainvoke({})
    assert not result.ok
    assert "ValueError" in (result.error or "")
    assert "后端不认这个参数" in (result.error or "")


async def test_invoke_timeout() -> None:
    async def slow(x: int) -> int:
        await asyncio.sleep(0.3)
        return x

    result = await _spec(slow, timeout=0.01).ainvoke({"x": 1})
    assert not result.ok
    assert "超时" in (result.error or "")


async def test_validation_failure_keeps_raw_arguments() -> None:
    """审计要看到模型到底传了什么，所以失败时保留原始入参而不是清洗后的。"""
    spec = _spec(_echo)
    result = await spec.ainvoke({"name": "a", "limit": "5"})
    assert not result.ok
    assert result.arguments == {"name": "a", "limit": "5"}


# --------------------------------------------------------------------- 装饰器
def test_decorator_with_explicit_id() -> None:
    @tool(id="plugin:acme.crm.lookup")
    def lookup(name: str) -> str:
        """按名字查客户。"""
        return name

    assert isinstance(lookup, ToolSpec)
    assert lookup.id == "plugin:acme.crm.lookup"
    assert lookup.name == "plugin_acme__crm__lookup"
    assert lookup.description == "按名字查客户。"


def test_decorator_without_id_falls_back_to_builtin() -> None:
    @tool
    def ping() -> str:
        return "pong"

    assert ping.id == "builtin.ping"


def test_tool_id_must_be_namespaced() -> None:
    with pytest.raises(ValueError):
        _spec(_echo, tool_id="search")


# --------------------------------------------------------------------- 批量注册
def test_register_tools_into_registry() -> None:
    registry = ToolRegistry("app-a")
    specs = [_spec(_echo, tool_id="module:demo.echo")]
    register_tools(registry, specs)
    # 注册表存的是可调用函数；Schema 由 ToolSpec 持有（agent 持有 specs 而不是回查注册表）
    assert registry.get("module:demo.echo") is specs[0].fn


def test_register_tools_rejects_duplicate_batch_atomically() -> None:
    """批内重复要在任何登记发生之前就报错——半成品注册表比启动失败更难查。"""
    registry = ToolRegistry("app-a")
    specs = [_spec(_echo, tool_id="module:demo.echo")] * 2
    with pytest.raises(ToolError):
        register_tools(registry, specs)
    assert registry.names() == ()


def test_register_tools_honours_override() -> None:
    registry = ToolRegistry("app-a")
    first = _spec(_echo, tool_id="module:demo.echo")
    second = _spec(_echo, tool_id="module:demo.echo")
    register_tools(registry, [first])
    with pytest.raises(Exception):
        register_tools(registry, [second])
    register_tools(registry, [second], override=True)
    assert registry.get("module:demo.echo") is second.fn
    assert registry.hidden("module:demo.echo") is first.fn


def test_build_plugin_tool_validates_name_and_builds_schema() -> None:
    """插件门面下沉到 SDK 后：名字校验与 Schema 推导都在 ``agentkit.tool``。"""
    from apexpilot.agentkit.tool import PluginToolDef, build_plugin_tool

    def add(a: int, b: int) -> int: ...

    tool_def = build_plugin_tool(add, desc="两数相加")
    assert isinstance(tool_def, PluginToolDef)
    assert tool_def.name == "add"
    assert tool_def.description == "两数相加"
    assert set(tool_def.parameters["properties"]) == {"a", "b"}

    with pytest.raises(ToolError):
        build_plugin_tool(add, desc="   ")
    with pytest.raises(ToolError):
        build_plugin_tool(add, desc="x", name="1bad")
