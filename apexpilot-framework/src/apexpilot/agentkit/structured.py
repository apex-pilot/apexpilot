"""结构化输出。

**为什么不是提示词技巧**：让模型"自己吐 JSON"在生产里必然偶发失败（多余逗号、
包装成 ```json 代码块、字段名漂移）。所以这里做三件事：

1. **能力位**：``ModelCapabilities.structured_output`` 声明供应商到哪一档
   （``json_schema`` / ``json_object`` / ``none``），装配期就能判断要走哪条路；
2. **降级链**：原生 schema → 原生 JSON 模式 + 本地校验 → 提示词约束 + 本地校验 + 有限次修复；
3. **本地校验**：只用标准库的最小 JSON Schema 子集校验器，失败抛
   :class:`StructuredOutputError`（带原始文本），**绝不返回"看起来像"的半成品**。

**流式不参与**：半截 JSON 无法校验，边流边校验必然失败或误判。
同时打开流式与结构化属于配置错误，装配期就报 :class:`StructuredRequiresNonStreamError`。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Sequence

from ..kernel.errors import ApexPilotError
from .message import Message
from .model import ModelProvider, ModelResponse

__all__ = (
    "StructuredOutputError",
    "StructuredRequiresNonStreamError",
    "ResponseFormat",
    "StructuredResult",
    "StructuredRunner",
    "extract_json_for_schema",
    "iter_json_candidates",
    "parse_json_text",
    "to_instruction",
    "validate_json",
    "Validator",
)

#: 能力位取值（与 ``ModelCapabilities.structured_output`` 同一套字符串）。
STRUCTURED_NONE = "none"
STRUCTURED_JSON_OBJECT = "json_object"
STRUCTURED_JSON_SCHEMA = "json_schema"

_KINDS = (STRUCTURED_JSON_SCHEMA, STRUCTURED_JSON_OBJECT, STRUCTURED_NONE)


class StructuredOutputError(ApexPilotError, ValueError):
    """结构化输出失败：解析不了或不符合 schema。

    带 ``text``（模型原样返回）与 ``errors``（校验错误列表）——排障时最需要的是原文，
    只给一句"格式错误"等于让人去猜。
    """

    code = "structured_output_invalid"

    def __init__(self, message: str, *, text: str = "", errors: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.text = text
        self.errors = tuple(errors)


class StructuredRequiresNonStreamError(ApexPilotError, ValueError):
    """流式与结构化同时打开（配置错误，不是运行时偶发）。"""

    code = "structured_requires_non_stream"


@dataclass(frozen=True)
class ResponseFormat:
    """要什么形状。``kind`` 取 ``none`` 时本类等于不启用。"""

    kind: str = STRUCTURED_JSON_SCHEMA
    schema: Optional[Mapping[str, Any]] = None
    strict: bool = True
    repair_attempts: int = 1

    def __post_init__(self) -> None:
        if self.kind not in _KINDS:
            raise ValueError(f"kind 必须是 {_KINDS}，当前 {self.kind!r}")
        if self.kind == STRUCTURED_JSON_SCHEMA and not self.schema:
            raise ValueError("kind=json_schema 必须给 schema")
        if self.repair_attempts < 0:
            raise ValueError("repair_attempts 不能为负")

    @property
    def enabled(self) -> bool:
        return self.kind != STRUCTURED_NONE


@dataclass(frozen=True)
class StructuredResult:
    """一次结构化调用的完整结果（不只是 value——排障要看它走了哪条路）。"""

    value: Any
    response: ModelResponse
    via: str
    repairs: int = 0
    meta: Mapping[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------- 最小校验器
_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "null": type(None),
}


def _type_ok(value: Any, expected: str) -> bool:
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    py = _TYPES.get(expected)
    if py is None:  # 未知类型不做限制（留扩展余地，不误杀）
        return True
    if expected == "object":
        return isinstance(value, dict)
    return isinstance(value, py)


def validate_json(value: Any, schema: Mapping[str, Any], *, path: str = "$") -> list[str]:
    """最小 JSON Schema 子集校验。

    只支持 ``type`` / ``properties`` / ``required`` / ``items`` / ``enum`` /
    ``minimum`` / ``maximum`` / ``minLength`` / ``maxLength`` / ``minItems`` /
    ``maxItems`` / ``pattern`` / ``additionalProperties: false``。
    **故意不支持** ``$ref`` / ``allOf``：需要它们说明数据结构已经复杂到该在宿主侧
    用真 schema 库校验，而不是塞进模型协议里。

    ``additionalProperties: false`` 与 ``pattern`` 是工具参数校验的硬需求：
    模型多传一个字段、少一个必填字段都必须在执行前拦下来（执行期才发现会浪费一次
    工具调用），正则约束（如路径、ID 形态）也常在工具 schema 里声明。
    """
    errors: list[str] = []

    expected = schema.get("type")
    if isinstance(expected, str) and not _type_ok(value, expected):
        errors.append(f"{path}: 期望 {expected}，实际 {type(value).__name__}")
        return errors
    if isinstance(expected, list):
        if not any(_type_ok(value, item) for item in expected):
            errors.append(f"{path}: 期望 {'/'.join(expected)}，实际 {type(value).__name__}")
            return errors

    enum = schema.get("enum")
    if isinstance(enum, (list, tuple)) and value not in enum:
        errors.append(f"{path}: 必须是 {list(enum)} 之一，实际 {value!r}")

    if isinstance(value, str):
        minimum = schema.get("minLength")
        if isinstance(minimum, int) and len(value) < minimum:
            errors.append(f"{path}: 长度 {len(value)} 小于 minLength={minimum}")
        maximum = schema.get("maxLength")
        if isinstance(maximum, int) and len(value) > maximum:
            errors.append(f"{path}: 长度 {len(value)} 大于 maxLength={maximum}")
        pattern = schema.get("pattern")
        if isinstance(pattern, str) and pattern:
            import re

            try:
                if not re.search(pattern, value):
                    errors.append(f"{path}: 不匹配 pattern {pattern!r}")
            except re.error:
                # 宿主写了非法正则：不因为 schema 自身的问题判定数据非法
                pass

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        low = schema.get("minimum")
        if isinstance(low, (int, float)) and value < low:
            errors.append(f"{path}: {value} 小于 minimum={low}")
        high = schema.get("maximum")
        if isinstance(high, (int, float)) and value > high:
            errors.append(f"{path}: {value} 大于 maximum={high}")

    if isinstance(value, dict):
        properties = schema.get("properties") or {}
        for name in schema.get("required") or ():
            if name not in value:
                errors.append(f"{path}.{name}: 缺少必填字段")
        for name, sub in properties.items():
            if name in value and isinstance(sub, Mapping):
                errors.extend(validate_json(value[name], sub, path=f"{path}.{name}"))
        # 严格模式：多传的字段在执行前就该拒掉（模型最容易「多带一个自以为有用的参数」）
        if schema.get("additionalProperties") is False:
            allowed = set(properties)
            for name in value:
                if name not in allowed:
                    errors.append(f"{path}: 不允许的字段 {name!r}")

    if isinstance(value, list):
        item_schema = schema.get("items")
        if isinstance(item_schema, Mapping):
            for index, item in enumerate(value):
                errors.extend(validate_json(item, item_schema, path=f"{path}[{index}]"))
        min_items = schema.get("minItems")
        if isinstance(min_items, int) and len(value) < min_items:
            errors.append(f"{path}: 数组长度 {len(value)} 小于 minItems={min_items}")
        max_items = schema.get("maxItems")
        if isinstance(max_items, int) and len(value) > max_items:
            errors.append(f"{path}: 数组长度 {len(value)} 大于 maxItems={max_items}")

    return errors


def _strip_fence(text: str) -> str:
    """去掉 ```json ... ``` 包裹。"""
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 2:
            body = "\n".join(lines[1:])
            if body.rstrip().endswith("```"):
                body = body.rstrip()[: -len("```")]
            return body.strip()
    return stripped


def _char_positions(text: str, ch: str) -> list[int]:
    return [i for i, c in enumerate(text) if c == ch]


def iter_json_candidates(text: str) -> list[Any]:
    """按出现顺序列出文本里所有「能完整闭合」的 JSON 结构（外层优先）。

    用 ``raw_decode`` 从每个 ``{`` / ``[`` 位置精确解析，而不是取「第一个 ``{``
    到最后一个 ``}``」——后者遇到前后缀文字或内层截断会整段失败。因为按位置升序
    扫描，位置在前的候选一定是更外层的结构（信封先于它的字段与元素）。

    **信封被截断时不会命中外层，但仍可能命中完整的内层片段**（例如
    ``{"scenes": [ {...`` 中的 ``scenes[0]``）。这是「解析出一个单元素而不是信封」
    的根因，也是 :func:`extract_json_for_schema` 存在的理由。
    """
    if not text:
        return []
    body = _strip_fence(text)
    decoder = json.JSONDecoder()
    found: list[Any] = []
    seen_starts: set[int] = set()
    for start in sorted(_char_positions(body, "{") + _char_positions(body, "[")):
        if start in seen_starts:
            continue
        seen_starts.add(start)
        try:
            obj, _end = decoder.raw_decode(body, start)
        except json.JSONDecodeError:
            continue
        found.append(obj)
    return found


def parse_json_text(text: str) -> Any:
    """解析模型返回的 JSON 文本（容忍 ```json 代码块包裹与前后缀解释）。

    只保证「拿到了一个合法 JSON」，不保证它符合期望结构——输出被截断时它会返回
    内层片段。带 schema 的场景请用 :func:`extract_json_for_schema`。
    """
    body = _strip_fence(text)
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        pass
    candidates = iter_json_candidates(text)
    if not candidates:
        raise ValueError("未找到可解析的完整 JSON 结构（疑似输出被截断）")
    return candidates[0]


Validator = Callable[[Any, Mapping[str, Any]], tuple[bool, list[str]]]
"""校验回调：``(候选, schema) -> (是否通过, 错误列表)``。

宿主可以传自己的校验器，把「宿主口径」（如必填字段显式为 null 也算缺失、缺字段时
补实际顶层键诊断）注入到择优过程；不传则用本模块的 :func:`validate_json`。
注入的是**判定**，不是错误文案：文案仍由调用方组装。
"""


def _default_validator(data: Any, schema: Mapping[str, Any]) -> tuple[bool, list[str]]:
    errors = validate_json(data, schema)
    return (not errors), errors


def extract_json_for_schema(
    text: str,
    schema: Optional[Mapping[str, Any]],
    *,
    validate: Optional[Validator] = None,
) -> tuple[Any, list[str]]:
    """提取 JSON 并挑选「最符合 schema」的候选。

    **不盲取第一个候选**：被截断的输出常能被解析出一个完整的内层片段（比如
    ``scenes[0]`` 这个对象），盲取会让校验报「缺少必填字段 scenes」——既掩盖了真实
    原因（截断），又让修复重试无法收敛（模型明明已经输出了 scenes，收到这个提示
    只会困惑）。

    择优顺序：

    1. 逐个候选做 schema 校验，**第一个通过的直接返回**（合法结果优先，兼顾
       「先解释后 JSON」「多个 JSON 块」等容忍场景）；
    2. 全不通过时，返回位置最靠外的候选 + 校验错误，并补「共解析出 N 个结构、
       最外层未通过」的诊断；
    3. 一个候选都解析不出来时，明确提示疑似截断。

    返回 ``(data, errors)``。``errors`` 为空表示解析 + 校验均通过。

    ``validate`` 传入时可替换校验判定（见 :data:`Validator`）：候选的择优顺序由本
    函数的「第一个通过的候选」决定，所以宿主的口径必须在这一步生效，否则会出现
    「SDK 认为通过、宿主认为缺字段」的双重结论。
    """
    check = validate or _default_validator
    if not text or not text.strip():
        return None, ["输出为空"]

    candidates = iter_json_candidates(text)
    if not candidates:
        return None, ["未找到可解析的完整 JSON 结构（疑似输出被截断）"]

    if not schema:
        return candidates[0], []

    all_errors: list[list[str]] = []
    for cand in candidates:
        ok, errors = check(cand, schema)
        if ok:
            return cand, []
        all_errors.append(errors)

    detail = list(all_errors[0]) if all_errors else ["未能通过 schema 校验"]
    if len(candidates) > 1:
        detail.append(
            f"共解析出 {len(candidates)} 个 JSON 结构，最外层未通过校验"
            f"（另有 {len(candidates) - 1} 个内层片段，疑似输出被截断后只剩局部结构）"
        )
    else:
        # 只有一个候选且没通过：要么模型理解错了结构，要么信封被截断、只闭合了
        # 内层。两种原因都指向同一件事，说清楚省一轮排查。
        detail.append("只解析出 1 个 JSON 结构且未通过校验，疑似输出被截断后仅剩局部结构")
    return candidates[0], detail


def to_instruction(fmt: ResponseFormat) -> str:
    """把 schema 说给模型听（降级路径用）。**只用于兜底，不是主路径**。"""
    if fmt.kind == STRUCTURED_JSON_OBJECT:
        return "只输出一个 JSON 对象，不要任何解释、不要 Markdown 代码块。"
    schema_text = json.dumps(dict(fmt.schema or {}), ensure_ascii=False, sort_keys=True)
    return (
        "只输出一个 JSON，且必须严格符合下面的 JSON Schema。"
        "不要任何解释、不要 Markdown 代码块。\n"
        f"JSON Schema: {schema_text}"
    )


class StructuredRunner:
    """在任意 ``ModelProvider`` 之上要结构化结果。

    不改变 ``ModelProvider`` 协议（否则所有适配器都要改一遍 ABI），而是**包一层**：

    ::

        runner = StructuredRunner(provider, ResponseFormat(schema=SCHEMA))
        result = await runner.ainvoke(messages)
        result.value       # 已通过校验的 dict
        result.via         # 实际走的档位，用于观测与排障
    """

    __slots__ = ("_provider", "_format", "_max_repair")

    def __init__(
        self,
        provider: ModelProvider,
        format: Optional[ResponseFormat] = None,  # noqa: A002 - 与协议字段同名更好读
        *,
        max_repair: Optional[int] = None,
    ) -> None:
        self._provider = provider
        self._format = format or ResponseFormat(
            kind=getattr(provider.capabilities, "structured_output", STRUCTURED_NONE)
        )
        if not self._format.enabled:
            raise ValueError("ResponseFormat.kind=none 时不要用 StructuredRunner，直接调 provider")
        self._max_repair = (
            self._format.repair_attempts if max_repair is None else max(0, max_repair)
        )

    # ------------------------------------------------------------------ 属性
    @property
    def via(self) -> str:
        """实际使用的档位：``json_schema`` / ``json_object`` / ``none``（提示词兜底）。"""
        declared = getattr(self._provider.capabilities, "structured_output", STRUCTURED_NONE)
        if self._format.kind == STRUCTURED_JSON_SCHEMA:
            return STRUCTURED_JSON_SCHEMA if declared == STRUCTURED_JSON_SCHEMA else (
                STRUCTURED_JSON_OBJECT
                if declared == STRUCTURED_JSON_OBJECT
                else STRUCTURED_NONE
            )
        return declared if declared in _KINDS else STRUCTURED_NONE

    async def ainvoke(self, messages: Sequence[Message], **options: Any) -> StructuredResult:
        """调一次（可能带修复），返回已校验结果。"""
        via = self.via
        request = list(messages)
        if via == STRUCTURED_NONE:
            # 降级到提示词：把 schema 说给模型听。这不是"主路径"，但比直接失败强。
            request = [*request, Message.user(to_instruction(self._format))]

        repairs = 0
        last_text = ""
        last_errors: list[str] = []
        while True:
            response = await self._provider.ainvoke(request, **options)
            last_text = response.message.text or ""
            value, last_errors = extract_json_for_schema(last_text, self._format.schema)
            if not last_errors:
                    return StructuredResult(
                        value=value,
                        response=response,
                        via=via,
                        repairs=repairs,
                        meta={"structured": {"via": via, "repairs": repairs}},
                    )

            if repairs >= self._max_repair:
                raise StructuredOutputError(
                    f"结构化输出校验失败（已修复 {repairs} 次）",
                    text=last_text,
                    errors=last_errors,
                )
            repairs += 1
            # 修复请求：把原文和错误一起回灌，比只说"再试一次"有效得多
            request = [
                *request,
                Message.assistant(last_text or None),
                Message.user(
                    "上面的输出不符合要求，错误如下：\n- "
                    + "\n- ".join(last_errors)
                    + "\n请只输出修正后的 JSON。"
                ),
            ]

    def astream(self, *args: Any, **kwargs: Any) -> Any:
        """流式 + 结构化是配置错误：立即报错，不要静默降级。"""
        raise StructuredRequiresNonStreamError(
            "结构化输出不支持流式：半截 JSON 无法校验。"
            "要流式就关掉 response_format，要结构化就别流式。"
        )
