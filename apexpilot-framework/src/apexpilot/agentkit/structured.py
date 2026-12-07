"""结构化输出（Q-20）。

**为什么不是提示词技巧**：让模型"自己吐 JSON"在生产里必然偶发失败（多余逗号、
包装成 ```json 代码块、字段名漂移）。所以这里做三件事：

1. **能力位**：``ModelCapabilities.structured_output`` 声明供应商到哪一档
   （``json_schema`` / ``json_object`` / ``none``），装配期就能判断要走哪条路；
2. **降级链**：原生 schema → 原生 JSON 模式 + 本地校验 → 提示词约束 + 本地校验 + 有限次修复；
3. **本地校验**：零依赖的最小 JSON Schema 子集校验器，失败抛
   :class:`StructuredOutputError`（带原始文本），**绝不返回"看起来像"的半成品**。

**流式不参与**：半截 JSON 无法校验，边流边校验必然失败或误判。
同时打开流式与结构化属于配置错误，装配期就报 :class:`StructuredRequiresNonStreamError`。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

from ..kernel.errors import ApexPilotError
from .message import Message
from .model import ModelProvider, ModelResponse

__all__ = (
    "StructuredOutputError",
    "StructuredRequiresNonStreamError",
    "ResponseFormat",
    "StructuredResult",
    "StructuredRunner",
    "validate_json",
    "to_instruction",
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
    ``minimum`` / ``maximum`` / ``minLength`` / ``maxLength``。
    **故意不支持** ``$ref`` / ``allOf``：需要它们说明数据结构已经复杂到该在宿主侧
    用真 schema 库校验，而不是塞进模型协议里。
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

    if isinstance(value, list):
        item_schema = schema.get("items")
        if isinstance(item_schema, Mapping):
            for index, item in enumerate(value):
                errors.extend(validate_json(item, item_schema, path=f"{path}[{index}]"))

    return errors


def parse_json_text(text: str) -> Any:
    """解析模型返回的 JSON 文本（容忍 ```json 代码块包裹）。"""
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 2:
            body = "\n".join(lines[1:])
            if body.rstrip().endswith("```"):
                body = body.rstrip()[: -len("```")]
            stripped = body.strip()
    return json.loads(stripped)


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
            try:
                value = parse_json_text(last_text)
            except (ValueError, TypeError) as exc:
                last_errors = [f"JSON 解析失败：{exc}"]
            else:
                last_errors = validate_json(value, self._format.schema or {})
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
