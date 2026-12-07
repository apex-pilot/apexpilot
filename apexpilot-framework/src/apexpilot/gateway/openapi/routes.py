"""OpenAPI 的查询与管理端点。

四条接口，正好对应「文档怎么被用起来」的四件事：

- ``GET  /openapi.json``        取文档（机器读）；
- ``GET  /openapi/operations``  查「注册了哪些接口」+ 覆盖度（人看）；
- ``POST /openapi/operations``  注册/更新一条（管理动作，带版本号）；
- ``DELETE /openapi/operations`` 注销一条。

为什么把管理动作也做成 HTTP 接口：这套东西的读者是「另一个团队」。
让对接方为了确认某个端点是否存在来翻源码，等于逼他们去读实现细节；
给一个只读清单，他们能自己核对。写操作保留给内部管理端，**必须挂在认证之后**——
本模块只管生成与注册，授权由挂载方决定（不应由文档模块自己决定谁能改文档）。
"""

from __future__ import annotations

from typing import Any

from ...adapters.http.router import Router
from ...adapters.http.types import Request, Response
from .generator import build_document
from .models import ErrorDoc, OperationSpec
from .registry import OpenAPIError, OpenAPINotFoundError, OpenAPIRegistry

__all__ = ("openapi_routes",)

_DOCUMENT_PATH = "/openapi.json"
_OPERATIONS_PATH = "/openapi/operations"


def openapi_routes(
    registry: OpenAPIRegistry,
    *,
    router: Router | None = None,
    document_path: str = _DOCUMENT_PATH,
    operations_path: str = _OPERATIONS_PATH,
    require_routes: bool = False,
) -> Router:
    """把文档与清单挂到一组路由上。

    :param router: 真实路由表。传了就做漂移校验（``require_routes`` 开启时）
        并在清单里给出「未写文档 / 文档指向空处」两个列表。
    :param require_routes: 取文档时是否因漂移而失败。默认关闭：生产环境里
        因为一条陈旧登记就让整个文档站 500，会让所有对接方一起停摆。
        所以默认「照常出文档 + 在清单里报漂移」，CI 里再开严格模式。
    """

    def _source() -> Any:
        # ``Router.routes`` 是方法而不是属性：写成属性会拿到一个绑定方法，
        # 漂移校验于是永远看到「零条真实路由」，把每条登记都报成 dangling。
        return router.routes() if router is not None else ()

    def document(request: Request) -> Response:
        try:
            payload = build_document(registry, _source(), require_routes=require_routes)
        except OpenAPIError as exc:
            return Response.error(500, exc.code, str(exc))
        return Response.json(
            payload,
            headers={
                # 文档会随注册表变化，缓存住会让对接方对着旧文档排查
                "cache-control": "no-store",
                "x-openapi-version": str(registry.version),
            },
        )

    def operations(request: Request) -> Response:
        catalog = registry.catalog(_source())
        return Response.json(
            {
                "version": registry.version,
                "count": len(registry),
                "tags": list(registry.tags()),
                "catalog": catalog,
                "operations": [record.as_dict() for record in registry.list()],
                "changes": [entry.as_dict() for entry in registry.changes(limit=20)],
            },
            headers={"cache-control": "no-store"},
        )

    def register_operation(request: Request) -> Response:
        try:
            payload = request.json()
        except ValueError as exc:
            return Response.error(400, "invalid_json", str(exc))
        if not isinstance(payload, dict):
            return Response.error(400, "invalid_operation", "请求体必须是 JSON 对象")
        try:
            spec = _spec_from_payload(payload)
            record = registry.register(spec, override=bool(payload.get("override", False)))
        except ValueError as exc:
            return Response.error(400, "invalid_operation", str(exc))
        except OpenAPIError as exc:
            return Response.error(409, exc.code, str(exc))
        return Response.json({"operation": record.as_dict(), "version": registry.version})

    def unregister_operation(request: Request) -> Response:
        method = request.query.get("method") or ""
        path = request.query.get("path") or ""
        if not method or not path:
            return Response.error(
                400, "invalid_operation", "需要 method 与 path 两个查询参数"
            )
        try:
            removed = registry.unregister(method, path)
        except OpenAPIError as exc:  # 保留：子类未来可能加校验
            return Response.error(400, exc.code, str(exc))
        if not removed:
            # 返回 404 而不是抛异常：注销一个不存在的接口是管理端的正常反馈，
            # 抛出去会被 HTTP 兜底映射成 500，运维会以为服务坏了。
            return Response.error(
                404,
                OpenAPINotFoundError.code,
                f"{method.upper()} {path} 未注册",
            )
        return Response.json({"removed": True, "version": registry.version})

    router_out = Router()
    router_out.get(document_path, document)
    router_out.get(operations_path, operations)
    router_out.post(operations_path, register_operation)
    router_out.add("DELETE", operations_path, unregister_operation)
    return router_out


def _spec_from_payload(payload: dict[str, Any]) -> OperationSpec:
    """把 HTTP 请求体翻译成 :class:`OperationSpec`。

    只认显式字段，不做「猜别名」：管理端写错字段名时应该收到 400，
    而不是得到一个默默丢了标签的接口描述。
    """
    errors = tuple(
        ErrorDoc(
            status=int(item.get("status", 500)),
            code=str(item.get("code", "error")),
            description=str(item.get("description", "")),
        )
        for item in payload.get("errors", []) or []
        if isinstance(item, dict)
    )
    return OperationSpec(
        method=str(payload.get("method", "")),
        path=str(payload.get("path", "")),
        summary=str(payload.get("summary", "")),
        description=str(payload.get("description", "")),
        operation_id=str(payload.get("operationId", "")),
        tags=tuple(str(tag) for tag in payload.get("tags", []) or []),
        request_schema=payload.get("requestSchema") or None,
        response_schema=payload.get("responseSchema") or None,
        errors=errors,
        deprecated=bool(payload.get("deprecated", False)),
        secured=bool(payload.get("secured", True)),
    )
