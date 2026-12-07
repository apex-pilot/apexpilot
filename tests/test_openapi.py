"""OpenAPI 生成、注册表与查询管理端点。

守的是四件事：

1. **文档不得指向不存在的端点**——漂移默认让生成失败，而不是产出一份看着没问题的文档；
2. **路径与方法只能有一个来源**（真实 ``Router``），否则手写片段迟早与实现分叉；
3. **变更必须留版本与审计**——外部方按文档写代码，静默变化比报错贵；
4. **管理动作要能失败得清楚**：重复注册 409、注销不存在 404、坏 JSON 400，
   而不是一律 500。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from apexpilot.adapters.http import ApexHttpApp, Request, Router
from apexpilot.gateway.openapi import (
    OPENAPI_VERSION,
    ErrorDoc,
    OpenAPIConflictError,
    OpenAPIError,
    OpenAPIInfo,
    OpenAPINotFoundError,
    OpenAPIRegistry,
    OperationSpec,
    build_document,
    openapi_routes,
)


def _registry() -> OpenAPIRegistry:
    return OpenAPIRegistry(OpenAPIInfo(title="Test API", version="1.2.3"), clock=lambda: "T0")


def _spec(**kwargs: Any) -> OperationSpec:
    base = {"method": "GET", "path": "/api/items", "summary": "列出条目"}
    base.update(kwargs)
    return OperationSpec(**base)  # type: ignore[arg-type]


# ---------------------------------------------------------------- 注册表
def test_register_then_get_and_list() -> None:
    registry = _registry()
    record = registry.register(_spec())

    assert record.version == 1
    assert registry.version == 1
    assert registry.get("get", "/api/items") is record
    assert registry.get("GET", "/api/items") is record
    assert [item.spec.path for item in registry.list()] == ["/api/items"]


def test_duplicate_registration_requires_explicit_override() -> None:
    registry = _registry()
    registry.register(_spec())
    with pytest.raises(OpenAPIConflictError):
        registry.register(_spec(summary="改个名字就想覆盖"))
    # 显式覆盖可以，且版本号递增（外部方据此决定要不要重拉文档）
    assert registry.register(_spec(summary="新版"), override=True).version == 2


def test_update_never_creates() -> None:
    """「更新」把自己变成「新建」时，拼错的路径会静默多出一个接口。"""
    registry = _registry()
    with pytest.raises(OpenAPINotFoundError):
        registry.update(_spec(path="/api/typo"))
    assert len(registry) == 0


def test_unregister_and_audit_trail() -> None:
    registry = _registry()
    registry.register(_spec())
    registry.register(_spec(method="POST", summary="建一个"))
    assert registry.unregister("post", "/api/items") is True
    assert registry.unregister("post", "/api/items") is False

    actions = [entry.action for entry in registry.changes()]
    assert actions == ["unregister", "register", "register"]  # 新的在前
    assert registry.version == 3


def test_list_filters_by_tag_and_method() -> None:
    registry = _registry()
    registry.register(_spec(tags=("items",)))
    registry.register(_spec(method="POST", summary="建一个", tags=("items", "write")))
    assert len(registry.list(tag="items")) == 2
    assert len(registry.list(tag="write")) == 1
    assert len(registry.list(method="post")) == 1
    assert registry.tags() == ("items", "write")


# ---------------------------------------------------------------- 生成
def test_document_shape() -> None:
    registry = _registry()
    registry.register(
        _spec(
            path="/api/items/{id}",
            summary="取一个",
            tags=("items",),
            request_schema={"type": "object", "properties": {"q": {"type": "string"}}},
            response_schema={"type": "object"},
            errors=(ErrorDoc(404, "not_found", "不存在"), ErrorDoc(403, "forbidden")),
        )
    )
    doc = build_document(registry, [("GET", "/api/items/{id}")])

    assert doc["openapi"] == OPENAPI_VERSION
    assert doc["info"]["title"] == "Test API"
    operation = doc["paths"]["/api/items/{id}"]["get"]
    assert operation["summary"] == "取一个"
    assert operation["operationId"] == "get_api_items_id"
    assert operation["parameters"] == [
        {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}
    ]
    assert operation["requestBody"]["content"]["application/json"]["schema"]["type"] == "object"
    assert set(operation["responses"]) == {"200", "404", "403"}
    assert (
        operation["responses"]["404"]["content"]["application/json"]["example"]["error"]["code"]
        == "not_found"
    )
    assert doc["components"]["schemas"]["Error"]["required"] == ["error"]
    assert doc["tags"] == [{"name": "items"}]


def test_secured_defaults_to_true_and_can_be_disabled() -> None:
    registry = _registry()
    registry.register(_spec())
    registry.register(_spec(method="POST", path="/public", summary="公开", secured=False))
    doc = build_document(registry, [("GET", "/api/items"), ("POST", "/public")])
    assert doc["paths"]["/api/items"]["get"]["security"] == [{"bearerAuth": []}]
    assert doc["paths"]["/public"]["post"]["security"] == []


def test_operation_id_is_stable_across_registrations() -> None:
    """用自增序号会让客户端生成代码每次注册都抖一次。"""
    first = _registry()
    first.register(_spec(path="/api/a-b"))
    second = _registry()
    second.register(_spec(path="/api/a-b"))
    assert (
        build_document(first, [("GET", "/api/a-b")])["paths"]["/api/a-b"]["get"]["operationId"]
        == build_document(second, [("GET", "/api/a-b")])["paths"]["/api/a-b"]["get"]["operationId"]
    )


def test_dangling_registration_fails_by_default() -> None:
    registry = _registry()
    registry.register(_spec(path="/api/gone"))
    with pytest.raises(OpenAPIError, match="真实路由中不存在"):
        build_document(registry, [("GET", "/api/items")])
    # 显式关闭后照常出文档：生产环境不该因为一条陈旧登记让文档站整体 500
    doc = build_document(registry, [("GET", "/api/items")], require_routes=False)
    assert "/api/gone" in doc["paths"]


def test_catalog_reports_both_directions() -> None:
    registry = _registry()
    registry.register(_spec(path="/api/gone"))

    router = Router()
    router.get("/api/items", lambda request: None)

    catalog = registry.catalog(router.routes())
    assert catalog["registered"] == 1
    assert catalog["routes"] == 1
    assert catalog["dangling"] == ["GET /api/gone"]  # 文档比实现旧
    assert catalog["undocumented"] == ["GET /api/items"]  # 实现没写文档


# ---------------------------------------------------------------- 管理端点
def _call(handler: Any, method: str, path: str, *, body: bytes = b"", query: Any = None):
    request = Request(
        method,
        path,
        query=query or {},
        headers={"content-type": "application/json"},
        body=body,
    )
    return handler(request)


def test_document_endpoint_returns_openapi_json() -> None:
    registry = _registry()
    registry.register(_spec())
    routes = openapi_routes(registry, router=None, require_routes=False)
    handler = next(
        r.handler for r in routes.routes() if r.method == "GET" and r.path == "/openapi.json"
    )

    response = _call(handler, "GET", "/openapi.json")
    assert response.status == 200
    assert response.headers["x-openapi-version"] == "1"
    assert json.loads(response.body)["openapi"] == OPENAPI_VERSION


def test_operations_endpoint_lists_registered_and_coverage() -> None:
    registry = _registry()
    registry.register(_spec(tags=("items",)))
    real = Router()
    real.get("/api/items", lambda request: None)
    real.post("/api/extra", lambda request: None)
    routes = openapi_routes(registry, router=real)

    handler = next(
        r.handler for r in routes.routes() if r.method == "GET" and r.path == "/openapi/operations"
    )
    payload = json.loads(_call(handler, "GET", "/openapi/operations").body)
    assert payload["count"] == 1
    assert payload["operations"][0]["tags"] == ["items"]
    assert payload["catalog"]["undocumented"] == ["POST /api/extra"]
    assert payload["catalog"]["dangling"] == []


def test_register_via_http_and_reject_bad_payload() -> None:
    registry = _registry()
    routes = openapi_routes(registry, require_routes=False)
    handler = next(
        r.handler for r in routes.routes() if r.method == "POST" and r.path == "/openapi/operations"
    )

    body = json.dumps(
        {"method": "post", "path": "/api/new", "summary": "新建", "tags": ["items"]}
    ).encode()
    response = _call(handler, "POST", "/openapi/operations", body=body)
    assert response.status == 200
    assert json.loads(response.body)["operation"]["method"] == "POST"

    # 重复注册 → 409（不是 500：管理端要能区分「已存在」与「服务坏了」）
    duplicate = _call(handler, "POST", "/openapi/operations", body=body)
    assert duplicate.status == 409

    # 坏 JSON → 400
    broken = _call(handler, "POST", "/openapi/operations", body=b"{not json")
    assert broken.status == 400
    assert json.loads(broken.body)["error"]["code"] == "invalid_json"

    # 缺 summary → 400（OperationSpec 的校验直接暴露成 400，而不是默默收下）
    missing = _call(
        handler,
        "POST",
        "/openapi/operations",
        body=json.dumps({"method": "GET", "path": "/api/y"}).encode(),
    )
    assert missing.status == 400
    assert json.loads(missing.body)["error"]["code"] == "invalid_operation"


def test_unregister_via_http() -> None:
    registry = _registry()
    registry.register(_spec())
    routes = openapi_routes(registry)
    handler = next(
        r.handler
        for r in routes.routes()
        if r.method == "DELETE" and r.path == "/openapi/operations"
    )

    response = _call(
        handler, "DELETE", "/openapi/operations", query={"method": "GET", "path": "/api/items"}
    )
    assert response.status == 200
    assert json.loads(response.body)["removed"] is True

    again = _call(
        handler, "DELETE", "/openapi/operations", query={"method": "GET", "path": "/api/items"}
    )
    assert again.status == 404

    missing_params = _call(handler, "DELETE", "/openapi/operations")
    assert missing_params.status == 400


# ---------------------------------------------------------------- ASGI 集成
class _Recorder:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def __call__(self, message: dict[str, Any]) -> None:
        self.messages.append(message)

    @property
    def status(self) -> int:
        return int(self.messages[0].get("status", 0))

    @property
    def body(self) -> bytes:
        return b"".join(
            msg.get("body", b"") for msg in self.messages if msg.get("type") == "http.response.body"
        )


def test_end_to_end_through_asgi_app() -> None:
    """真实装配路径：Router + ApexHttpApp，不进任何测试替身。"""
    registry = _registry()
    registry.register(_spec())

    main = Router()
    main.get("/api/items", lambda request: None)
    docs = openapi_routes(registry, router=main)
    for route in docs.routes():
        main.add(route.method, route.path, route.handler)

    app = ApexHttpApp(router=main)
    recorder = _Recorder()

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/openapi.json",
        "headers": [],
        "query_string": b"",
        "state": {},
    }
    asyncio.run(app(scope, receive, recorder))

    assert recorder.status == 200
    assert json.loads(recorder.body)["paths"]["/api/items"]["get"]["summary"] == "列出条目"
