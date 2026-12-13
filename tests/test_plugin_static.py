"""静态解析（不执行插件代码）的行为契约

宿主注册插件工具之前，只能通过 AST 知道「有哪些工具、参数长什么样」。这份静态
推导必须与运行期 :func:`apexpilot.plugin.tool.build_schema` 说同一件事 —— 否则会
出现「注册成功但调不通」（schema 说必填、运行时其实可选，或类型对不上）。

所以这里既有逐条规则测试，也有一条**一致性测试**：同一段源码分别走静态推导与
运行期推导，断言 ``properties`` / ``required`` 完全对齐。
"""

from __future__ import annotations

import json

from apexpilot.plugin.static import (
    allowed_hosts_from_source,
    allowed_hosts_from_tree,
    find_tool_function,
    params_schema_from_code,
    sample_params_from_code,
    sample_params_from_schema,
)
from apexpilot.plugin.tool import build_schema

SRC = '''
from apexpilot.plugin import Ctx, tool


ALLOWED_HOSTS = ["api.example.com", "*.corp.example.com"]


@tool(desc="查天气")
def weather(ctx: Ctx, city: str, days: int = 3) -> dict:
    """查天气

    Args:
        city: 城市名
        days: 预报天数
    """
    return {}


@tool(desc="批量处理")
def batch(items: list[str], flag: bool = False, *, limit: int) -> dict:
    return {}


@tool(desc="可选参数")
def optional(label: str | None = None, mode: str = "a") -> dict:
    return {}
'''


# ── 工具清单与 schema ──────────────────────────────────────────────


def test_finds_named_tool_and_defaults_to_first():
    node, name = find_tool_function(SRC, "batch")
    assert name == "batch" and node is not None
    node, name = find_tool_function(SRC)  # 没指定就取第一个
    assert name == "weather"


def test_syntax_error_is_treated_as_no_tool():
    assert find_tool_function("def broken(:") == (None, "")


def test_ctx_is_not_exposed_and_descriptions_come_from_docstring():
    schema = params_schema_from_code(SRC, "weather")
    assert "ctx" not in schema["properties"]
    assert schema["properties"]["city"] == {"type": "string", "description": "城市名"}
    # days 有默认值 → 不是必填，但 docstring 的说明仍在
    assert schema["properties"]["days"]["description"] == "预报天数"
    assert schema["required"] == ["city"]


def test_list_annotation_becomes_array_of_items():
    schema = params_schema_from_code(SRC, "batch")
    assert schema["properties"]["items"] == {"type": "array", "items": {"type": "string"}}


def test_keyword_only_without_default_is_required():
    schema = params_schema_from_code(SRC, "batch")
    assert "limit" in schema["required"], "kwonly 没默认值必须必填，否则运行时 TypeError"


def test_union_with_none_is_optional():
    schema = params_schema_from_code(SRC, "optional")
    assert schema["properties"]["label"]["type"] == "string"
    # 注解层可选 → 即使没有字面量默认值也不算必填
    assert schema["required"] == []


def test_unknown_annotation_degrades_to_string():
    schema = params_schema_from_code(
        "from apexpilot.plugin import tool\n\n"
        "@tool(desc='x')\n"
        "def f(weird: SomeUnknownType) -> dict:\n"
        "    return {}\n",
        "f",
    )
    assert schema["properties"]["weird"] == {"type": "string"}


# ── 出网白名单 ──────────────────────────────────────────────────────


def test_allowed_hosts_from_source_keeps_order_and_skips_blank():
    assert allowed_hosts_from_source(SRC) == ["api.example.com", "*.corp.example.com"]


def test_allowed_hosts_supports_annotated_assignment():
    code = 'ALLOWED_HOSTS: list[str] = ["a.example.com"]\n'
    assert allowed_hosts_from_tree(__import__("ast").parse(code)) == ["a.example.com"]


def test_allowed_hosts_is_empty_when_not_declared_or_not_literal():
    assert allowed_hosts_from_source("VALUE = 1\n") == []
    assert allowed_hosts_from_source('ALLOWED_HOSTS = [x for x in "ab"]\n') == []


# ── 试跑示例参数 ────────────────────────────────────────────────────


def test_sample_params_prefers_real_defaults():
    params = sample_params_from_code(SRC, "weather")
    assert params["days"] == 3, "有字面量默认值就用它，比任何启发式都准"
    assert params["city"] == "杭州", "city 命中城市启发式"


def test_sample_params_uses_enum_before_heuristics():
    schema = {
        "type": "object",
        "properties": {"mode": {"type": "string", "enum": ["fast", "slow"]}},
    }
    assert sample_params_from_schema(schema) == {"mode": "fast"}


def test_sample_params_never_confuses_type():
    # int 参数不该拿到字符串示例
    schema = {"type": "object", "properties": {"city_id": {"type": "integer"}}}
    assert isinstance(sample_params_from_schema(schema)["city_id"], int)


def test_sample_params_skips_none_default():
    schema = {"type": "object", "properties": {"q": {"type": "string"}}}
    assert sample_params_from_schema(schema, {"q": None}) == {}


# ── 一致性：静态推导 == 运行期推导 ─────────────────────────────────


def test_static_and_runtime_schema_agree():
    """同一段源码：AST 推导 vs 真函数推导，properties / required 必须一致。"""
    from apexpilot.plugin import Ctx, tool  # noqa: F401 - 供 exec 的源码使用

    namespace: dict[str, object] = {}
    exec(compile(SRC, "<plugin-static-parity>", "exec"), namespace)  # noqa: S102

    for name in ("weather", "batch", "optional"):
        static = params_schema_from_code(SRC, name)
        runtime = build_schema(namespace[name])
        assert static["properties"].keys() == runtime["properties"].keys(), name
        assert sorted(static["required"]) == sorted(runtime["required"]), name
        for key, prop in static["properties"].items():
            assert prop.get("type") == runtime["properties"][key].get("type"), f"{name}.{key}"
            assert prop.get("items") == runtime["properties"][key].get("items"), f"{name}.{key}"
        # 序列化一次，确保两边都能进 JSON 请求体
        json.dumps(static)
