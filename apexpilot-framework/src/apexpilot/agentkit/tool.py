"""工具定义：把「一个 Python 函数」变成「模型能看懂、能安全调用的工具」。

三件事在这里闭环：

1. **生成 JSON Schema**——从签名与类型注解推导，供模型理解参数；
2. **按 Schema 校验实参**——模型给的参数不可信，必须挡住；
3. **封装调用**——同步/异步统一，异常收敛成结果对象。

不支持的注解在**构造期**就报错，不做「尽力而为」。理由是
Schema 一旦悄悄生成错，模型会按错的 Schema 传参，错误要跑到业务逻辑里才暴露，
排查成本远高于当场拒绝。

参数校验默认严格：类型不做隐式转换，未知参数直接报错。隐式转换会让模型永远学不会
正确类型（``"5"`` 能跑通，``"5 个"`` 才炸）；未知参数静默丢弃会掩盖拼写错误
（``limt=5`` 被吃掉，``limit`` 用默认值），表现为「执行了但结果不对」——最难查的
一类问题。宽容是显式开关，不是默认。
"""

from __future__ import annotations

import asyncio
import enum
import inspect
import re
import types
from dataclasses import dataclass, field
from typing import (
    Any,
    Callable,
    Iterable,
    Literal,
    Mapping,
    Optional,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)

from ..kernel.context import ToolRegistry, flatten_tool_name, split_tool_id

__all__ = (
    "ToolSpec",
    "ToolResult",
    "ToolError",
    "ToolArgumentError",
    "UnsupportedTypeError",
    "tool",
    "register_tools",
    "build_schema",
    "validate_arguments",
    "PluginToolDef",
    "build_plugin_tool",
)


class ToolError(Exception):
    """工具层错误基类。"""


class ToolArgumentError(ToolError, ValueError):
    """实参不符合 Schema。错误信息固定含工具 id、字段路径、期望、实际。"""


class UnsupportedTypeError(ToolError, TypeError):
    """函数签名里出现了不支持生成 Schema 的类型注解。"""


#: 生成的 Schema 片段类型别名，纯为标注方便。
_JSON = dict[str, Any]

_PY_TO_JSON: dict[Any, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
}


def _kind_name(value: Any) -> str:
    """给出「实际是什么」的人话描述，报错信息里要用。"""
    return f"{value!r}（{type(value).__name__}）"


# --------------------------------------------------------------------- Schema 生成
def _schema_for(annotation: Any, *, field_name: str) -> tuple[_JSON, bool]:
    """把单个类型注解翻译成 JSON Schema 片段。

    返回 ``(schema, is_optional)``：``is_optional`` 为真表示该参数可以缺席或为 ``None``，
    调用方据此决定是否放进 ``required``。

    :raises UnsupportedTypeError: 注解不在支持范围内
    """
    if annotation is inspect.Parameter.empty or annotation is Any:
        # 无注解不是错误：能生成 {} 表示「任意」，只是失去了校验能力
        return {}, False

    if annotation in _PY_TO_JSON:
        return {"type": _PY_TO_JSON[annotation]}, False

    origin = get_origin(annotation)

    # Optional[T] 与 `T | None` 是同一件事，Python 3.11 起两者的 origin 不同
    if origin is Union or origin is types.UnionType:
        branches = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(branches) != 1:
            raise UnsupportedTypeError(
                f"参数 {field_name} 的注解 {annotation!r} 是多分支联合类型；"
                "JSON Schema 的 oneOf 在多数模型上效果差，请拆成两个工具，"
                "或改用 Literal / Enum 约束取值"
            )
        inner, _ = _schema_for(branches[0], field_name=field_name)
        return inner, True

    if origin is Literal:
        values = list(get_args(annotation))
        if not values:
            raise UnsupportedTypeError(f"参数 {field_name} 的 Literal 没有任何取值")
        schema: _JSON = {"enum": values}
        first = values[0]
        if type(first) in _PY_TO_JSON:
            schema["type"] = _PY_TO_JSON[type(first)]
        return schema, False

    if isinstance(annotation, type) and issubclass(annotation, enum.Enum):
        values = [member.value for member in annotation]
        schema = {"enum": values}
        if values and type(values[0]) in _PY_TO_JSON:
            schema["type"] = _PY_TO_JSON[type(values[0])]
        if annotation.__doc__:
            schema["description"] = annotation.__doc__.strip().splitlines()[0]
        return schema, False

    if origin in (list, tuple):
        args = get_args(annotation)
        if origin is tuple:
            # 只支持同质可变长元组 tuple[T, ...]；固定长度元组会退化成 oneOf 组合
            if len(args) != 2 or args[1] is not Ellipsis:
                raise UnsupportedTypeError(
                    f"参数 {field_name} 的元组必须是 tuple[T, ...] 形式（同质可变长），"
                    f"当前为 {annotation!r}"
                )
            item_annotation = args[0]
        else:
            item_annotation = args[0] if args else Any
        items, _ = _schema_for(item_annotation, field_name=f"{field_name}[]")
        return {"type": "array", "items": items}, False

    if origin is dict:
        args = get_args(annotation)
        if not args:
            return {"type": "object"}, False
        if len(args) != 2 or args[0] is not str:
            raise UnsupportedTypeError(
                f"参数 {field_name} 的字典键必须是 str，当前为 {annotation!r}；"
                "JSON 对象的键本来就是字符串"
            )
        values, _ = _schema_for(args[1], field_name=f"{field_name}{{}}")
        return {"type": "object", "additionalProperties": values}, False

    if isinstance(annotation, type) and hasattr(annotation, "__dataclass_fields__"):
        raise UnsupportedTypeError(
            f"参数 {field_name} 是 dataclass（{annotation.__name__}）；嵌套结构请先拍平成 "
            "dict[str, T]，或拆成独立工具"
        )

    raise UnsupportedTypeError(
        f"参数 {field_name} 的注解 {annotation!r} 不支持生成 JSON Schema；"
        "支持的类型：str / int / float / bool / list[T] / tuple[T, ...] / "
        "dict[str, T] / Optional[T] / Literal[...] / Enum"
    )


def build_schema(fn: Callable[..., Any], *, skip: tuple[str, ...] = ()) -> _JSON:
    """从函数签名生成 JSON Schema（``type=object``）。

    ``required`` 的判定：既没有默认值、又不是 ``Optional``，才算必需。两者都不满足
    时模型可以省略该参数——把它标成必需会让模型凭空编一个值出来。

    :param skip: 从 Schema 里排除的参数名。用于宿主注入的上下文参数（如插件工具
        的 ``ctx``）——它们由宿主传入，模型既看不到也不应该去传。
    """
    target = inspect.unwrap(fn)
    signature = inspect.signature(target)
    try:
        hints = get_type_hints(target)
    except Exception as exc:  # 注解里引用了无法求值的名字（前向引用写错等）
        raise UnsupportedTypeError(
            f"无法解析 {getattr(target, '__name__', target)!r} 的类型注解：{exc}"
        ) from exc

    properties: _JSON = {}
    required: list[str] = []

    skipped = frozenset(skip)
    for name, parameter in signature.parameters.items():
        if name in skipped:
            continue
        if parameter.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            raise UnsupportedTypeError(
                f"函数 {signature} 使用了 *args / **kwargs；工具参数必须是具名参数，"
                "否则无法生成确定的 Schema"
            )
        if parameter.kind is inspect.Parameter.POSITIONAL_ONLY:
            raise UnsupportedTypeError(f"函数 {signature} 含仅位置参数 {name}；模型只能按名传参")

        annotation = hints.get(name, parameter.annotation)
        schema, is_optional = _schema_for(annotation, field_name=name)
        if is_optional and schema:
            # 用扩展键而不是 type 数组（["string", "null"]）：多数模型的函数调用
            # Schema 只接受单个 type，数组形式会被忽略或被拒
            schema = {**schema, "x-nullable": True}
        if parameter.default is not inspect.Parameter.empty:
            default = parameter.default
            if isinstance(default, enum.Enum):
                default = default.value
            # 默认值放进 Schema：既让模型知道推荐值，也让「省略」有确定语义
            if _jsonable(default):
                schema = {**schema, "default": default}
        else:
            if not is_optional:
                required.append(name)
        properties[name] = schema

    return {
        "type": "object",
        "properties": properties,
        "required": required,
        # 生成期就声明封闭：模型看到的契约与校验行为一致
        "additionalProperties": False,
    }


def _jsonable(value: Any) -> bool:
    return isinstance(value, (str, int, float, bool, list, dict)) or value is None


def _doc_summary(doc: Optional[str]) -> str:
    """取 docstring 的首段作为工具描述，跳过 Args/参数 段落。"""
    if not doc:
        return ""
    lines: list[str] = []
    for line in doc.strip().splitlines():
        stripped = line.strip()
        if stripped.startswith(("Args:", "Arguments:", "参数:", "参数：")):
            break
        if not stripped:
            if lines:
                break
            continue
        lines.append(stripped)
    return " ".join(lines)


# ----------------------------------------------------------------------- 参数校验
def _validate_value(value: Any, schema: Mapping[str, Any], path: str, errors: list[str]) -> None:
    """按 Schema 片段校验单个值，问题追加进 ``errors``（一次报全，不要挤牙膏）。"""
    expected = schema.get("type")
    if expected == "string":
        if not isinstance(value, str):
            errors.append(f"字段 {path}：期望 string，实际 {_kind_name(value)}")
            return
    elif expected == "integer":
        # bool 是 int 的子类，必须显式排除，否则 True 会被当成 1 混过去
        if isinstance(value, bool) or not isinstance(value, int):
            errors.append(f"字段 {path}：期望 integer，实际 {_kind_name(value)}")
            return
    elif expected == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            errors.append(f"字段 {path}：期望 number，实际 {_kind_name(value)}")
            return
    elif expected == "boolean":
        if not isinstance(value, bool):
            errors.append(f"字段 {path}：期望 boolean，实际 {_kind_name(value)}")
            return
    elif expected == "array":
        if not isinstance(value, list):
            errors.append(f"字段 {path}：期望 array，实际 {_kind_name(value)}")
            return
        item_schema = schema.get("items") or {}
        for index, item in enumerate(value):
            _validate_value(item, item_schema, f"{path}[{index}]", errors)
    elif expected == "object":
        if not isinstance(value, Mapping):
            errors.append(f"字段 {path}：期望 object，实际 {_kind_name(value)}")
            return
        value_schema = schema.get("additionalProperties")
        if isinstance(value_schema, Mapping):
            for key, item in value.items():
                _validate_value(item, value_schema, f"{path}.{key}", errors)

    if "enum" in schema and value not in schema["enum"]:
        allowed = "、".join(repr(item) for item in schema["enum"])
        errors.append(f"字段 {path}：取值必须是 {allowed} 之一，实际 {value!r}")


def validate_arguments(spec: ToolSpec, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """校验并清洗实参，返回可安全 ``**kwargs`` 展开的字典。

    :raises ToolArgumentError: 有任何一处不合法（信息里一次列全）
    """
    if not isinstance(arguments, Mapping):
        raise ToolArgumentError(f"工具 {spec.id} 的实参必须是映射，实际 {_kind_name(arguments)}")

    schema = spec.parameters
    properties: Mapping[str, Any] = schema.get("properties") or {}
    required: Iterable[str] = schema.get("required") or ()

    errors: list[str] = []
    cleaned: dict[str, Any] = {}

    for name in required:
        if name not in arguments:
            expected = (properties.get(name) or {}).get("type", "任意")
            errors.append(f"字段 {name}：缺少必需参数（期望 {expected}）")

    for name, value in arguments.items():
        if name not in properties:
            if spec.strict:
                available = "、".join(properties) or "（无）"
                errors.append(f"未知参数 {name}（可用参数：{available}）")
            # 非严格模式：丢掉未知参数并继续，但类型校验绝不放松
            continue
        if value is None:
            # Optional[T] 生成的 Schema 带 x-nullable；没有它的参数拿到 None 等同类型不符
            declared = properties[name] or {}
            if declared.get("x-nullable"):
                cleaned[name] = None
                continue
            if declared.get("type"):
                errors.append(f"字段 {name}：不允许为 null（注解未声明 Optional）")
                continue
        _validate_value(value, properties[name], name, errors)
        cleaned[name] = value

    if errors:
        raise ToolArgumentError(f"工具 {spec.id} 参数校验失败：\n  " + "\n  ".join(errors))
    return cleaned


# -------------------------------------------------------------------------- 结果
@dataclass(frozen=True)
class ToolResult:
    """一次工具调用的结果。

    工具失败是**正常业务结果**，不是异常：返回 ``ok=False`` 让 agent 决定要不要重试
    或换个工具，而不是让异常穿透整个执行链。
    """

    ok: bool
    value: Any = None
    error: Optional[str] = None
    arguments: Mapping[str, Any] = field(default_factory=dict)
    tool_call_id: Optional[str] = None


#: 把校验后的参数 dict 交给底层函数的方式。
#:
#: 工具有两种来源，调用形态天生不同：``@tool`` / from_function 从签名推导，
#: 参数按关键字展开（``fn(a=1, b=2)``）；from_schema 的 schema 是宿主手写的，
#: handler 只收一个 dict（``fn({"a": 1, "b": 2})``）。
#: 做成「构造期选一个调用器」而不是运行时 bool 分支：形态在造工具时就定了，
#: 执行路径只有一条。
_Invoker = Callable[[Callable[..., Any], Mapping[str, Any]], Any]


def _invoke_by_kwargs(fn: Callable[..., Any], kwargs: Mapping[str, Any]) -> Any:
    """按关键字展开。用于 schema 从签名推导出来的工具。"""
    return fn(**kwargs)


def _invoke_by_params(fn: Callable[..., Any], kwargs: Mapping[str, Any]) -> Any:
    """整包传一个 dict。用于 schema 手写、handler 只收 params 的工具。"""
    return fn(dict(kwargs))


#: ``@tool`` 之后还要能读到的原函数元信息。
#: ``frozen=True`` 不能赋值，只能用 ``__getattr__`` 代理。
_PROXIED_ATTRS = frozenset({"__name__", "__qualname__", "__module__", "__doc__", "__wrapped__"})


# ------------------------------------------------------------------------ 工具定义
@dataclass(frozen=True)
class ToolSpec:
    """一个可供模型调用的工具。构造即完成 Schema 生成，构造失败说明这个函数不能当工具用。"""

    id: str
    fn: Callable[..., Any]
    parameters: Mapping[str, Any]
    description: str = ""
    strict: bool = True
    timeout: Optional[float] = None
    _name: Optional[str] = None
    _invoker: _Invoker = field(default=_invoke_by_kwargs, repr=False, compare=False)

    def __post_init__(self) -> None:
        # 命名空间是硬要求：没有它，内置/模块/插件/MCP 工具会挤在一个平坦名字空间里
        split_tool_id(self.id)
        if not callable(self.fn):
            raise ToolError(f"工具 {self.id} 的 fn 必须可调用")
        object.__setattr__(self, "_name", self._name or flatten_tool_name(self.id))

        # ``__doc__`` 必须直接写到实例上：类上的 ``ToolSpec.__doc__`` 会先被查到，
        # ``__getattr__`` 根本不会触发。不修的话 ``@tool`` 之后 ``fn.__doc__``
        # 返回的是「一个可供模型调用的工具……」这句类文档，而不是使用者写的说明。
        target = inspect.unwrap(self.fn)
        if "__doc__" not in self.__dict__:
            object.__setattr__(self, "__doc__", getattr(target, "__doc__", None))

    @property
    def name(self) -> str:
        """给模型 API 用的扁平名（很多模型的函数名不接受点号与冒号）。"""
        assert self._name is not None  # __post_init__ 已保证
        return self._name

    @classmethod
    def from_function(
        cls,
        fn: Callable[..., Any],
        *,
        id: Optional[str] = None,
        description: Optional[str] = None,
        strict: bool = True,
        timeout: Optional[float] = None,
    ) -> ToolSpec:
        """从函数推导工具定义。"""

        target = inspect.unwrap(fn)
        tool_id = id or f"builtin.{getattr(target, '__name__', 'unnamed')}"
        return cls(
            id=tool_id,
            fn=fn,
            parameters=build_schema(fn),
            description=description if description is not None else _doc_summary(target.__doc__),
            strict=strict,
            timeout=timeout,
            _invoker=_invoke_by_kwargs,
        )

    @classmethod
    def from_schema(
        cls,
        fn: Callable[..., Any],
        *,
        id: str,
        parameters: Mapping[str, Any],
        description: str = "",
        strict: bool = True,
        timeout: Optional[float] = None,
        pass_params: bool = True,
    ) -> ToolSpec:
        """用**已有的 JSON Schema** 构造工具，而不是从函数签名推导。

        宿主常有一批工具：schema 手写在注册表里、handler 只收一个 params dict
        （``async def handler(params: dict) -> dict``）。这类工具走不了
        :meth:`from_function`——签名里没有参数信息，推导出来是个空对象，
        模型看不到任何字段。

        本方法让它们直接接进来，不必为了适配而改写签名。

        参数:
            fn: 工具实现。``pass_params=True`` 时按 ``fn(params)`` 调用。
            id: 带命名空间的工具 id（例：``builtin.read_file``）。
            parameters: 完整 JSON Schema，形如
                ``{"type": "object", "properties": {...}, "required": [...]}``。
            pass_params: True 表示 fn 接收单个 dict；False 表示按关键字参数展开。
        """
        if not isinstance(parameters, Mapping) or not parameters:
            raise ToolError(
                f"工具 {id} 的 parameters 必须是完整的 JSON Schema（含 type/properties），"
                f"当前为 {parameters!r}"
            )
        return cls(
            id=id,
            fn=fn,
            parameters=dict(parameters),
            description=description,
            strict=strict,
            timeout=timeout,
            _invoker=_invoke_by_params if pass_params else _invoke_by_kwargs,
        )

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """直接调用底层函数，**不做参数校验**。

        为什么需要：``@tool`` 之后这个函数还得能在测试、内部编排里当普通函数用。
        否则被装饰一次就失去「函数」身份，只能写 ``await spec.ainvoke({"x": 1})``
        自己拼 dict——既不自然，也让调用方被迫知道 ToolSpec 的存在。

        需要按 Schema 校验参数时用 :meth:`ainvoke`：那是给模型准备的入口，
        它同时负责把异常转成 ``ToolResult(ok=False)``，不让错误穿透执行链。

        注意：本方法**不校验也不捕获**，参数错了就让 Python 自己报 TypeError，
        工具内部抛的异常也原样上浮——这两件事都是调用方（不是模型）自己写错的，
        包成 ``ok=False`` 反而掩盖问题。
        """
        return self.fn(*args, **kwargs)

    def __getattr__(self, item: str) -> Any:
        """把元信息代理到原函数。

        ``frozen=True`` 不能直接赋值，但装饰器不该让函数丢掉身份：``@tool`` 之后
        ``fn.__name__`` / ``fn.__doc__`` 仍要能读，否则日志里、测试失败信息里、
        ``functools.wraps`` 链里全是 ``ToolSpec``，根本看不出是哪个工具。

        只代理白名单里的几个名字，其余属性缺失照常抛 ``AttributeError``——
        不能让 ``hasattr(spec, "任何东西")`` 都返回 True。
        """
        if item in _PROXIED_ATTRS:
            # 用 object.__getattribute__ 避开自递归（若 fn 尚未赋值，__getattr__ 会重入）
            fn = object.__getattribute__(self, "fn")
            return getattr(inspect.unwrap(fn), item, None)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {item!r}")

    def schema(self) -> dict[str, Any]:
        """给模型看的工具描述（扁平名 + 说明 + 参数 Schema）。"""
        return {
            "name": self.name,
            "description": self.description,
            "parameters": dict(self.parameters),
        }

    async def ainvoke(
        self, arguments: Mapping[str, Any], *, tool_call_id: Optional[str] = None
    ) -> ToolResult:
        """校验参数并调用。任何失败都收敛成 ``ok=False``，不向上抛。"""
        try:
            cleaned = validate_arguments(self, arguments)
        except ToolArgumentError as exc:
            # 保留原始入参：审计时要看到模型到底传了什么
            return ToolResult(
                ok=False, error=str(exc), arguments=dict(arguments), tool_call_id=tool_call_id
            )

        try:
            if self.timeout is not None:
                value = await asyncio.wait_for(self._call(cleaned), timeout=self.timeout)
            else:
                value = await self._call(cleaned)
        except asyncio.TimeoutError:
            return ToolResult(
                ok=False,
                error=f"工具 {self.id} 执行超时（{self.timeout}s）",
                arguments=cleaned,
                tool_call_id=tool_call_id,
            )
        except Exception as exc:  # 工具内部异常是正常业务结果
            return ToolResult(
                ok=False,
                error=f"{type(exc).__name__}: {exc}",
                arguments=cleaned,
                tool_call_id=tool_call_id,
            )
        return ToolResult(ok=True, value=value, arguments=cleaned, tool_call_id=tool_call_id)

    async def _call(self, kwargs: Mapping[str, Any]) -> Any:
        """调用底层函数。

        参数怎么交给 ``fn`` 由构造期选定的 :attr:`_invoker` 决定（展开成关键字，
        或整包传一个 dict），这里不做形态判断。

        同步函数在事件循环里直接调用，不自动丢线程池——是否阻塞由工具自己负责。
        """
        result = self._invoker(self.fn, kwargs)
        if inspect.isawaitable(result):
            return await result
        return result


def tool(
    func: Optional[Callable[..., Any]] = None,
    *,
    id: Optional[str] = None,
    description: Optional[str] = None,
    strict: bool = True,
    timeout: Optional[float] = None,
) -> Any:
    """把函数声明成工具。

    用法::

        @tool(id="plugin:acme.crm.lookup")
        def lookup(name: str, limit: int = 5) -> dict: ...

        @tool                      # 省略 id 时归入 builtin 命名空间
        def ping() -> str: ...

    省略 ``id`` 只适合框架内置工具；业务工具请显式给出带命名空间的 id，
    否则不同模块的同名工具会在注册表里撞车。
    """

    def wrap(fn: Callable[..., Any]) -> ToolSpec:
        return ToolSpec.from_function(
            fn, id=id, description=description, strict=strict, timeout=timeout
        )

    if func is None:
        return wrap
    return wrap(func)


def register_tools(
    registry: ToolRegistry,
    specs: Iterable[ToolSpec],
    *,
    override: bool = False,
) -> None:
    """把一批工具登记进注册表。

    先做整批校验再逐个登记：批内重复 id 会在**任何登记发生之前**报错，不会留下
    「注册了一半」的注册表——半成品注册表比启动失败更难排查。

    注册表存的是**可调用函数**（``spec.fn``），不是 ``ToolSpec`` 本身：注册表的语义是
    「名字 → 可调用」，供“这个工具存不存在”的索引与命名空间冲突检测；参数 Schema 由
    ``ToolSpec`` 持有，调用方应继续持有 specs，而不要从注册表反查后再拼 Schema。
    """
    batch = tuple(specs)
    seen: dict[str, int] = {}
    problems: list[str] = []
    for index, spec in enumerate(batch):
        if spec.id in seen:
            problems.append(
                f"工具 {spec.id} 在本批中重复出现（第 {seen[spec.id] + 1} 与第 {index + 1} 项）"
            )
        else:
            seen[spec.id] = index
    if problems:
        raise ToolError("批量注册失败：\n  " + "\n  ".join(problems))

    for spec in batch:
        registry.register(spec.id, spec.fn, override=override)


# ------------------------------------------------------------------ 插件工具
#: 插件工具名允许的形态：字母/数字/下划线，不以数字开头，最长 64。与宿主内置工具同名规则，
#: 因为两者最终都会进同一份给模型的工具数组。
_PLUGIN_TOOL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


@dataclass(frozen=True)
class PluginToolDef:
    """插件作者写的工具在**容器内**的样子：名字 + 描述 + 实现 + 参数 Schema。

    与 :class:`ToolSpec` 的区别是定位：``ToolSpec`` 是宿主侧「能直接调、带 id 与调用形态」的
    规格；``PluginToolDef`` 是插件进程里「刚从 ``@tool`` 装饰出来、还没注册进任何表」的产物。
    插件运行时的注册表由宿主侧持有（见 ``runner`` 读 ``TOOL_REGISTRY``），SDK 不存全局态。
    """

    name: str
    description: str
    fn: Callable[..., Any]
    parameters: _JSON
    tags: tuple[str, ...] = ()


def build_plugin_tool(
    fn: Callable[..., Any],
    *,
    desc: str,
    name: Optional[str] = None,
    tags: Iterable[str] = (),
    skip: Iterable[str] = (),
) -> PluginToolDef:
    """把一个可调用对象变成 :class:`PluginToolDef`（校验名字 + 生成参数 Schema）。

    **只做构造，不做注册**：注册与否、注册到哪张表，是插件运行时的事。

    :param fn: 工具实现（同步/异步皆可）。
    :param desc: 给模型看的描述；空描述直接拒绝——模型靠它判断何时调用。
    :param name: 工具名，缺省取函数名。
    :param tags: 可选标签，供宿主分组展示。
    :param skip: 不进 Schema 的参数名（宿主注入的 ``ctx`` 一类）。
    """
    if not desc or not desc.strip():
        raise ToolError("@tool(desc=...) 不能为空：模型靠它判断何时调用这个工具")
    tool_name = name or getattr(fn, "__name__", "")
    if not isinstance(tool_name, str) or not _PLUGIN_TOOL_NAME.fullmatch(tool_name):
        raise ToolError(
            f"工具名非法: {tool_name!r}（只允许字母/数字/下划线，且不以数字开头）"
        )
    return PluginToolDef(
        name=tool_name,
        description=desc.strip(),
        fn=fn,
        parameters=build_schema(fn, skip=tuple(skip)),
        tags=tuple(tags),
    )
