"""从注册表推导 OpenAPI 文档。

生成的每一段都来自两处**已经存在的事实**，不再有第三份：

- 路径与方法：来自 ``Router`` 的真实路由（所以要传 ``routes`` 进来做漂移校验）；
- 摘要、标签、Schema、错误：来自 :class:`OperationSpec`。

漂移校验默认开启：注册了但没有对应路由的接口会让生成**失败**，而不是产出一份
指向空处的文档。文档比实现"新"是最坏的一种过期——外部方照着它写代码，
联调时才发现端点不存在。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from .models import HTTP_METHODS, OperationSpec
from .registry import OpenAPIError, OpenAPIRegistry

__all__ = ("OPENAPI_VERSION", "build_document")

OPENAPI_VERSION = "3.1.0"

_PARAM = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

#: 统一错误体。与 ``Response.error()`` 的形状一致——文档与实现不一致时，
#: 生成器是对的、实现是错的（或反过来），但至少不能两边各写一份。
_ERROR_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["error"],
    "properties": {
        "error": {
            "type": "object",
            "required": ["code", "message"],
            "properties": {
                "code": {"type": "string", "description": "机器可读的错误代号"},
                "message": {"type": "string", "description": "给人看的说明"},
            },
        }
    },
}


def build_document(
    registry: OpenAPIRegistry,
    routes: Iterable[Any] = (),
    *,
    require_routes: bool = True,
) -> dict[str, Any]:
    """生成 OpenAPI 文档（dict，可直接 ``Response.json`` 出去）。

    :param require_routes: 为 ``True`` 时，注册表里任何一条在真实路由中找不到对应项，
        都抛 :class:`OpenAPIError`。关掉只在「文档先行、实现后到」的少数流程里合理。
    """
    records = registry.list()
    actual = _normalize(routes)

    if require_routes:
        dangling = [
            f"{record.spec.method} {record.spec.path}"
            for record in records
            if record.spec.key not in actual
        ]
        if dangling:
            raise OpenAPIError(
                "以下接口已登记但真实路由中不存在：" + "、".join(sorted(dangling))
            )

    paths: dict[str, dict[str, Any]] = {}
    for record in records:
        spec = record.spec
        paths.setdefault(spec.path, {})[spec.method.lower()] = _operation(
            spec, version=record.version
        )

    document: dict[str, Any] = {
        "openapi": OPENAPI_VERSION,
        "info": registry.info.as_dict(),
        "paths": paths,
        "components": {
            "securitySchemes": {
                "bearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "bearerFormat": "JWT",
                }
            },
            "schemas": {"Error": _ERROR_SCHEMA},
        },
    }
    if registry.info.servers:
        document["servers"] = [{"url": url} for url in registry.info.servers]

    tags = registry.tags()
    if tags:
        # 顶层声明标签：前端文档站据此分组，顺序稳定（注册表已排序）
        document["tags"] = [{"name": name} for name in tags]
    return document


def _operation(spec: OperationSpec, *, version: int) -> dict[str, Any]:
    operation: dict[str, Any] = {
        "summary": spec.summary,
        "operationId": spec.operation_id or _default_operation_id(spec),
        "responses": _responses(spec),
        # 非标准字段，但管理端要能回答「这条描述是第几版」——只给文档版本号不够细
        "x-operation-version": version,
    }
    if spec.description:
        operation["description"] = spec.description
    if spec.tags:
        operation["tags"] = list(spec.tags)
    if spec.deprecated:
        operation["deprecated"] = True

    parameters = [
        {"name": name, "in": "path", "required": True, "schema": {"type": "string"}}
        for name in _params(spec.path)
    ]
    if parameters:
        operation["parameters"] = parameters

    if spec.request_schema is not None:
        operation["requestBody"] = {
            "required": True,
            "content": {"application/json": {"schema": dict(spec.request_schema)}},
        }

    # 默认要求认证：默认公开会把「忘了加认证的内部接口」当成公开接口写进文档
    operation["security"] = [{"bearerAuth": []}] if spec.secured else []
    return operation


def _responses(spec: OperationSpec) -> dict[str, Any]:
    responses: dict[str, Any] = {}
    ok: dict[str, Any] = {"description": "成功"}
    if spec.response_schema is not None:
        ok["content"] = {"application/json": {"schema": dict(spec.response_schema)}}
    responses["200"] = ok

    for error in spec.errors:
        entry: dict[str, Any] = {
            "description": error.description or f"错误 {error.code}",
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/Error"},
                }
            },
        }
        # 用 examples 带上具体代号：客户端按 code 分支，光有 schema 不够
        entry["content"]["application/json"]["example"] = {
            "error": {"code": error.code, "message": error.description or error.code}
        }
        responses[str(error.status)] = entry
    return responses


def _default_operation_id(spec: OperationSpec) -> str:
    """``POST /api/items/{id}`` → ``post_api_items_id``。

    不用自增序号：序号每次注册都变，客户端的生成代码会跟着抖。
    """
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", spec.path).strip("_").lower()
    return f"{spec.method.lower()}_{slug}" if slug else spec.method.lower()


def _params(path: str) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for match in _PARAM.finditer(path):
        seen.setdefault(match.group(1), None)
    return tuple(seen)


def _normalize(routes: Iterable[Any]) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for item in routes:
        method = getattr(item, "method", None)
        path = getattr(item, "path", None)
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            method, path = item[0], item[1]
        if not method or not path:
            continue
        method_text = str(method).strip().upper()
        if method_text not in HTTP_METHODS:
            continue
        out.add((method_text, str(path)))
    return out
