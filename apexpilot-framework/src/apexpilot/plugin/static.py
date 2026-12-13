"""从插件源码**静态**提取工具清单 —— 不执行插件代码

宿主在注册插件工具之前必须知道「有哪些工具、参数长什么样」，但插件是不可信代码，
不能 import 它。所以这里用 AST 解析 ``tool.py``：带 ``@tool`` 的函数 → 名字、描述、
参数 JSON Schema、以及模块级的出网白名单。

## 与运行期 schema 推导的关系

:func:`build_params_schema` 和 :func:`apexpilot.plugin.tool.build_schema` 回答同一个
问题（参数 schema 是什么），区别只在输入：这里是 AST 节点，那里是真实的函数对象
（靠 ``inspect`` + ``typing``）。规则表（``TYPE_MAP``、``Optional`` / ``Literal`` /
``list[...]`` 的展开方式）以本模块为准，运行期那边必须与之对齐 ——
``sdk/tests/test_plugin_static.py`` 用同一批函数做一致性断言，两边不会悄悄漂移。

## 解析策略

不认识的一律降级为 ``string``：宁可让模型传错类型，也不要因为解析不出注解导致
工具注册失败 —— 那样用户完全看不到这个工具，比类型不准难查得多。

## 不做什么

- 不执行代码、不 import 插件（``ast.literal_eval`` 只读字面量）；
- 不做安全判定（越界 import 的拦截在宿主的静态扫描里，见 ``ast_guard``）。
"""

from __future__ import annotations

import ast
import re
from typing import Any

#: 注解名 → JSON Schema 类型。运行期 ``agentkit.tool._schema_for`` 必须与之一致。
TYPE_MAP: dict[str, str] = {
    "str": "string",
    "int": "integer",
    "float": "number",
    "bool": "boolean",
    "list": "array",
    "dict": "object",
}

#: 参数名/说明里的常见语义 → 示例值。只用来让用户少敲几个字，
#: 跑之前他可以改；不参与注册、不参与校验，猜错也没有副作用。
SAMPLE_NAME_HINTS: tuple[tuple[re.Pattern[str], Any], ...] = (
    (re.compile(r"(city|城市|地区|location|address)", re.I), "杭州"),
    (re.compile(r"(keyword|关键词|搜索|search|query|^q$)", re.I), "测试"),
    (re.compile(r"(url|link|网址|链接|endpoint|href)", re.I), "https://example.com"),
    (re.compile(r"(phone|mobile|手机|电话|tel)", re.I), "13800138000"),
    (re.compile(r"(e[-_]?mail|邮箱)", re.I), "test@example.com"),
    (re.compile(r"(date|日期|时间|time|start|end|截止)", re.I), "2025-01-01"),
    (re.compile(r"(name|名称|标题|title)", re.I), "示例"),
    (re.compile(r"(days?|天数)", re.I), 3),
    (re.compile(r"(count|数量|条数|limit|size|page|页码|top)", re.I), 10),
    (re.compile(r"(id|编号)$", re.I), "1"),
)

#: 没有别的线索时的兜底：能通过该 JSON Schema 类型校验的最小形态
SAMPLE_TYPE_FALLBACK: dict[str, Any] = {
    "integer": 0,
    "number": 0,
    "boolean": False,
    "array": [],
    "object": {},
    "string": "",
    "null": None,
}


def _name_of(node: ast.AST) -> str:
    """取 Name / Attribute 的末段名字（``typing.Optional`` → ``Optional``）。"""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _is_none_node(node: ast.AST) -> bool:
    return (isinstance(node, ast.Constant) and node.value is None) or (
        isinstance(node, ast.Name) and node.id == "None"
    )


def _literal_values(node: ast.AST) -> list[Any]:
    """从 ``Literal["a", "b"]`` 的 slice 里取值。"""
    if isinstance(node, ast.Tuple):
        out: list[Any] = []
        for elt in node.elts:
            if isinstance(elt, ast.Constant):
                out.append(elt.value)
        return out
    if isinstance(node, ast.Constant):
        return [node.value]
    return []


def annotation_to_schema(node: ast.AST | None) -> tuple[dict[str, Any], bool]:
    """AST 类型注解 → ``(JSON Schema, 是否可选)``。"""
    if node is None:
        return {"type": "string"}, False

    if isinstance(node, ast.Name):
        mapped = TYPE_MAP.get(node.id)
        if mapped:
            return {"type": mapped}, False
        if node.id == "None":
            return {"type": "null"}, True
        return {"type": "string"}, False

    if isinstance(node, ast.Constant):
        return ({"type": "null"}, True) if node.value is None else ({"type": "string"}, False)

    if isinstance(node, ast.Subscript):
        base = _name_of(node.value)
        if base in ("list", "List", "Sequence", "tuple", "Tuple", "set", "Set"):
            inner, _ = annotation_to_schema(node.slice)
            return {"type": "array", "items": inner}, False
        if base in ("dict", "Dict", "Mapping"):
            return {"type": "object"}, False
        if base == "Optional":
            inner, _ = annotation_to_schema(node.slice)
            return inner, True
        if base == "Literal":
            return {"type": "string", "enum": _literal_values(node.slice)}, False
        return {"type": "string"}, False

    # X | None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        if _is_none_node(node.right):
            inner, _ = annotation_to_schema(node.left)
            return inner, True
        if _is_none_node(node.left):
            inner, _ = annotation_to_schema(node.right)
            return inner, True
        return {"type": "string"}, False

    return {"type": "string"}, False


def _param_desc(doc: str, name: str) -> str:
    """从 docstring 的 Args 段提取参数说明。"""
    if not doc:
        return ""
    m = re.search(rf"^\s*{re.escape(name)}\s*[:：]\s*(.+)$", doc, re.MULTILINE)
    return m.group(1).strip() if m else ""


def decorator_kwarg(dec: ast.AST, key: str) -> Any:
    """安全读取装饰器关键字参数（只接受字面量，不 eval）。"""
    if not isinstance(dec, ast.Call):
        return None
    for kw in dec.keywords:
        if kw.arg == key:
            try:
                return ast.literal_eval(kw.value)
            except (ValueError, TypeError):
                return None
    return None


def is_tool_decorator(dec: ast.AST) -> bool:
    """``@tool(...)`` 或 ``@tool``。"""
    if isinstance(dec, ast.Call):
        return _name_of(dec.func) == "tool"
    return _name_of(dec) == "tool"


def build_params_schema(fn: ast.FunctionDef | ast.AsyncFunctionDef, doc: str) -> dict[str, Any]:
    """从函数签名生成 JSON Schema（``ctx`` 参数跳过）。"""
    args = fn.args
    positional = [*args.posonlyargs, *args.args]
    defaults = args.defaults

    # 有默认值的参数一定在末尾，据此算必填
    required_count = len(positional) - len(defaults)

    props: dict[str, Any] = {}
    required: list[str] = []

    for idx, arg in enumerate(positional):
        if arg.arg == "ctx":
            continue
        schema, optional = annotation_to_schema(arg.annotation)
        desc = _param_desc(doc, arg.arg)
        if desc:
            schema["description"] = desc
        props[arg.arg] = schema
        if idx < required_count and not optional:
            required.append(arg.arg)

    # 仅关键字参数（* 之后的）：没给默认值就是必填 —— 之前全都当可选，
    # 模型可能整个不传，运行时就 TypeError: missing keyword-only argument
    for idx, arg in enumerate(args.kwonlyargs):
        if arg.arg == "ctx":
            continue
        schema, optional = annotation_to_schema(arg.annotation)
        desc = _param_desc(doc, arg.arg)
        if desc:
            schema["description"] = desc
        props[arg.arg] = schema
        has_default = idx < len(args.kw_defaults) and args.kw_defaults[idx] is not None
        if not has_default and not optional:
            required.append(arg.arg)

    return {
        "type": "object",
        "properties": props,
        "required": required,
        "additionalProperties": False,
    }


def _sample_value(name: str, schema: dict[str, Any]) -> Any:
    """给一个参数猜一个「能看懂的试跑值」（枚举优先，其次名字/说明启发式）。"""
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        return enum[0]
    declared = str(schema.get("type") or "string")
    # strip：结尾的 ``$`` 锚点必须落在名字/说明的最后一个字符上。以前不 strip 时
    # 拼出来的串总带一个尾空格，``(id|编号)$`` 这条启发式永远匹配不上 ——
    # ``event_id`` 只能拿到类型兜底的空串，看着就像「参数没解析出来」。
    haystack = f"{name} {schema.get('description') or ''}".strip()
    for pattern, value in SAMPLE_NAME_HINTS:
        if not pattern.search(haystack):
            continue
        # 猜出来的值类型要跟声明类型对得上，否则运行时按错类型处理更糟
        if declared in ("integer", "number") and isinstance(value, (int, float)):
            if not isinstance(value, bool):
                return value
            continue
        if declared == "string" and isinstance(value, str):
            return value
        continue
    return SAMPLE_TYPE_FALLBACK.get(declared, "")


def sample_params_from_schema(
    schema: dict[str, Any] | None, defaults: dict[str, Any] | None = None
) -> dict[str, Any]:
    """按 JSON Schema（可叠加真实默认值）给一份试跑参数。

    ``defaults`` 来自函数签名的字面量默认值 —— 那是作者的真实意图，比任何启发式
    都准；默认值为 ``None`` 的参数直接跳过（它本来就可省略）。
    """
    props = (schema or {}).get("properties") or {}
    if not isinstance(props, dict):
        return {}
    out: dict[str, Any] = {}
    for name, raw in props.items():
        prop = raw if isinstance(raw, dict) else {}
        if defaults is not None and name in defaults:
            value = defaults[name]
            if value is not None:
                out[name] = value
            continue
        out[name] = _sample_value(name, prop)
    return out


def param_defaults(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, Any]:
    """取函数签名里的字面量默认值（非字面量一律跳过，不 eval）。"""
    out: dict[str, Any] = {}
    args = fn.args
    positional = [*args.posonlyargs, *args.args]
    offset = len(positional) - len(args.defaults)
    for idx, node in enumerate(args.defaults):
        try:
            out[positional[offset + idx].arg] = ast.literal_eval(node)
        except (ValueError, TypeError):
            continue
    for idx, node in enumerate(args.kw_defaults):
        if node is None:
            continue
        try:
            out[args.kwonlyargs[idx].arg] = ast.literal_eval(node)
        except (ValueError, TypeError):
            continue
    return out


def iter_tool_functions(
    tree: ast.Module,
) -> list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, ast.AST]]:
    """模块顶层带 ``@tool`` 的函数 → ``[(函数节点, 装饰器节点)]``。"""
    out: list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, ast.AST]] = []
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if is_tool_decorator(dec):
                out.append((node, dec))
                break
    return out


def find_tool_function(
    code: str, tool: str | None = None
) -> tuple[ast.FunctionDef | ast.AsyncFunctionDef | None, str]:
    """在源码里找目标工具函数，返回 ``(函数节点, 工具名)``；找不到返回 ``(None, "")``。

    先按装饰器名/函数名精确匹配，匹配不上就退回第一个工具（试跑场景：用户没指定
    工具名时，默认跑插件里第一个，行为与生成器的默认一致）。
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None, ""
    found = [
        (node, str(decorator_kwarg(dec, "name") or node.name))
        for node, dec in iter_tool_functions(tree)
    ]
    if not found:
        return None, ""
    if tool:
        for node, name in found:
            if name == tool or node.name == tool:
                return node, name
    return found[0]


def params_schema_from_code(code: str, tool: str | None = None) -> dict[str, Any] | None:
    """从 ``tool.py`` 源码推导目标工具的 JSON Schema（与运行期同一套口径）。"""
    fn, _ = find_tool_function(code, tool)
    if fn is None:
        return None
    return build_params_schema(fn, ast.get_docstring(fn) or "")


def sample_params_from_code(code: str, tool: str | None = None) -> dict[str, Any]:
    """从 ``tool.py`` 源码推导目标工具的「试跑示例参数」（无工具时返回空 dict）。"""
    fn, _ = find_tool_function(code, tool)
    if fn is None:
        return {}
    schema = build_params_schema(fn, ast.get_docstring(fn) or "")
    return sample_params_from_schema(schema, param_defaults(fn))


def allowed_hosts_from_tree(tree: ast.Module) -> list[str]:
    """解析模块级 ``ALLOWED_HOSTS = ["api.x.com"]``（只接受字面量，不 eval）。

    为什么放在模块级而不是装饰器参数：出网白名单是**插件级**策略，一个插件里的
    多个工具共享同一份目标域名；写成模块常量也便于生成器一次性写对。

    支持 ``ALLOWED_HOSTS = [...]`` 与 ``ALLOWED_HOSTS: list[str] = [...]`` 两种写法。
    解析失败一律当作「没声明」（返回空列表），不抛异常 —— 声明写错不该导致插件
    无法加载。
    """
    for node in tree.body:
        value_node: ast.AST | None = None
        if isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "ALLOWED_HOSTS" for t in node.targets):
                value_node = node.value
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == "ALLOWED_HOSTS":
                value_node = node.value

        if value_node is None:
            continue
        try:
            raw = ast.literal_eval(value_node)
        except (ValueError, TypeError):
            return []
        if isinstance(raw, (list, tuple, set)):
            return [str(x).strip() for x in raw if isinstance(x, str) and str(x).strip()]
        return []
    return []


def allowed_hosts_from_source(code: str) -> list[str]:
    """解析源码里的 ``ALLOWED_HOSTS``；语法错误按「没声明」处理。"""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    return allowed_hosts_from_tree(tree)


__all__ = [
    "SAMPLE_NAME_HINTS",
    "SAMPLE_TYPE_FALLBACK",
    "TYPE_MAP",
    "allowed_hosts_from_source",
    "allowed_hosts_from_tree",
    "annotation_to_schema",
    "build_params_schema",
    "decorator_kwarg",
    "find_tool_function",
    "is_tool_decorator",
    "iter_tool_functions",
    "param_defaults",
    "params_schema_from_code",
    "sample_params_from_code",
    "sample_params_from_schema",
]
