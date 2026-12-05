"""节点 config 的 schema 生成与校验。

**与 ``agentkit/tool`` 的分工**：工具入参来自模型，刻意要求扁平（``_schema_for``
明确拒绝 dataclass）；节点 config 来自图配置，由人编写、要存库、会演进，
允许结构化。所以这里复用「类型 → JSON Schema」的**规则**，但多支持一层
dataclass，不复用那个函数本身（见``docs/实施/裁决-Q09.md`` 的实施偏差记录）。
"""

from __future__ import annotations

import dataclasses
import inspect
import types
from enum import Enum
from typing import Any, Literal, Mapping, Union, get_args, get_origin, get_type_hints

__all__ = ("config_schema", "validate_config")

_PY_TO_JSON: dict[Any, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
}

_JSON = dict[str, Any]


def _schema_for(annotation: Any, *, where: str) -> tuple[_JSON, bool]:
    """把类型注解翻译成 JSON Schema 片段，返回 ``(schema, is_optional)``。"""
    if annotation is inspect.Parameter.empty or annotation is Any:
        return {}, True

    if annotation in _PY_TO_JSON:
        return {"type": _PY_TO_JSON[annotation]}, False

    origin = get_origin(annotation)

    # Optional[T] 与 `T | None`
    if origin is Union or origin is types.UnionType:
        branches = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(branches) == 1:
            inner, _ = _schema_for(branches[0], where=where)
            return inner, True
        return {}, True

    if origin is list:
        args = get_args(annotation)
        if not args:
            return {"type": "array"}, False
        inner, _ = _schema_for(args[0], where=f"{where}[]")
        return {"type": "array", "items": inner}, False

    if origin is dict:
        args = get_args(annotation)
        value_schema: _JSON = {}
        if len(args) == 2:
            value_schema, _ = _schema_for(args[1], where=f"{where}{{}}")
        return {"type": "object", "additionalProperties": value_schema}, False

    # 用 `is Literal` 而不是 `str(origin).endswith("Literal")`：后者靠 typing 的
    # repr 表示来判定语义，换个 Python 版本（或任何名字以 Literal 结尾的 origin）
    # 就会静默错判——枚举约束会悄悄消失，配置校验随之变松。
    if origin is Literal:
        values = list(get_args(annotation))
        schema: _JSON = {"enum": values}
        if values and all(type(v) is type(values[0]) for v in values):
            schema["type"] = _PY_TO_JSON.get(type(values[0]), "string")
        return schema, False

    if isinstance(annotation, type) and issubclass(annotation, Enum):
        values = [member.value for member in annotation]
        schema = {"enum": values}
        if values and all(type(v) is type(values[0]) for v in values):
            schema["type"] = _PY_TO_JSON.get(type(values[0]), "string")
        return schema, False

    if dataclasses.is_dataclass(annotation) and isinstance(annotation, type):
        return _dataclass_schema(annotation), False

    # 未知类型不阻断：生成 {} 表示「任意」，只失去校验能力
    return {}, False


def _dataclass_schema(model: type) -> _JSON:
    """dataclass → ``type=object`` 的 schema。

    用 :func:`get_type_hints` 而不是 ``field.type``：后者在
    ``from __future__ import annotations`` 下是字符串。
    """
    try:
        hints = get_type_hints(model)
    except Exception:  # noqa: BLE001 - 注解解析失败时退化为「任意」
        hints = {}

    properties: _JSON = {}
    required: list[str] = []
    for field in dataclasses.fields(model):
        annotation = hints.get(field.name, field.type)
        schema, optional = _schema_for(annotation, where=field.name)
        has_default = field.default is not dataclasses.MISSING
        has_factory = field.default_factory is not dataclasses.MISSING  # type: ignore[misc]

        if has_default:
            schema = {**schema, "default": _jsonable(field.default)}
        elif has_factory:
            schema = {**schema, "default": [] if origin_is_sequence(annotation) else {}}
        elif not optional:
            required.append(field.name)

        if field.metadata.get("description"):
            schema = {**schema, "description": field.metadata["description"]}
        properties[field.name] = schema

    result: _JSON = {"type": "object", "properties": properties}
    if required:
        result["required"] = required
    return result


def origin_is_sequence(annotation: Any) -> bool:
    return get_origin(annotation) is list


def _jsonable(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    return repr(value)


def config_schema(annotation: Any) -> _JSON:
    """生成节点 config 的 JSON Schema。

    ``annotation`` 可以是 dataclass、基础类型、``Mapping`` 等；无法解析时返回
    空 schema（表示「任意」），**不阻断**——没有校验能力胜过装配失败。
    """
    if annotation is inspect.Parameter.empty:
        return {}
    schema, _ = _schema_for(annotation, where="config")
    return schema


def validate_config(config: Mapping[str, Any], schema: _JSON) -> tuple[str, ...]:
    """按 schema 校验 config，返回问题列表（空表示通过）。"""
    return tuple(_validate(config, schema, "config"))


def _validate(value: Any, schema: _JSON, path: str) -> list[str]:
    if not schema:
        return []

    enum = schema.get("enum")
    if enum is not None and value not in enum:
        return [f"{path} 必须是 {enum} 之一，当前为 {value!r}"]

    expected = schema.get("type")
    if expected is None:
        return []

    if expected == "object":
        if not isinstance(value, Mapping):
            return [f"{path} 必须是对象，当前为 {type(value).__name__}"]
        problems: list[str] = []
        properties = schema.get("properties") or {}
        for name in schema.get("required") or ():
            if name not in value:
                problems.append(f"{path}.{name} 是必填字段，缺少")
        for name, sub in properties.items():
            if name in value:
                problems.extend(_validate(value[name], sub, f"{path}.{name}"))
        return problems

    if expected == "array":
        if not isinstance(value, (list, tuple)):
            return [f"{path} 必须是数组，当前为 {type(value).__name__}"]
        problems = []
        items = schema.get("items") or {}
        for index, item in enumerate(value):
            problems.extend(_validate(item, items, f"{path}[{index}]"))
        return problems

    checker = {
        "string": lambda v: isinstance(v, str),
        "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        "boolean": lambda v: isinstance(v, bool),
    }.get(expected)
    if checker is not None and not checker(value):
        return [f"{path} 必须是 {expected}，当前为 {type(value).__name__}"]
    return []
