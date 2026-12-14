"""ToolBridge 管理面板：只读默认、写操作按需开放、文件持久化。

守四件事：

1. **写操作默认不存在**（404 而非 403）——挂上就暴露增删接口是攻击面，不是配置项；
2. **策略先于入库**——白名单不允许的接口不该"存好了但一调就被拒"；
3. **文件存储可恢复**——重启后声明还在，损坏文件不拖垮启动；
4. **页面不含用户数据**——声明内容只经 textContent 写入，HTML 本身是静态的。
"""

from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path
from typing import Any

import pytest

from apexpilot.adapters.http import ApexHttpApp, Request, Router
from apexpilot.gateway.tool_bridge import (
    ADMIN_HTML,
    AsyncToolSpecStore,
    BridgePolicy,
    HttpToolSpec,
    JsonFileToolSpecStore,
    MemoryToolSpecStore,
    install_tool_admin,
    tool_admin_paths,
    tool_admin_routes,
)


def _spec(tool_id: str = "crm.get_user", **kwargs: Any) -> HttpToolSpec:
    base = {
        "tool_id": tool_id,
        "method": "GET",
        "url": "https://api.example.com/users/{id}",
        "description": "按 ID 查用户",
        "parameters": {"id": {"type": "string"}},
        "required": ("id",),
    }
    base.update(kwargs)
    return HttpToolSpec(**base)  # type: ignore[arg-type]


def _req(method: str, path: str, *, body: bytes = b"", query: Any = None) -> Request:
    return Request(
        method, path, query=query or {}, headers={"content-type": "application/json"}, body=body
    )


def _route(router: Router, method: str, path: str):
    route, params, _ = router.match(method, path)
    assert route is not None, f"{method} {path} 未注册"
    return route.handler, params


def _call(handler, request: Request):
    """调用处理函数并取回响应。

    面板处理函数统一写成协程（仓库可能是异步实现），而这里的用例是同步函数，
    所以用 ``asyncio.run`` 驱动一次——不是第二套调用路径，只是把 await 落到同步测试里。
    """
    result = handler(request)
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    return result


# ── 只读默认 ────────────────────────────────────────────────────────


def test_page_is_served_as_html():
    router = tool_admin_routes(MemoryToolSpecStore())
    handler, _ = _route(router, "GET", "/_tools")
    response = _call(handler, _req("GET", "/_tools"))
    assert response.status == 200
    assert response.headers["content-type"].startswith("text/html")
    assert b"ToolBridge" in response.body


def test_read_only_by_default_write_routes_absent():
    router = tool_admin_routes(MemoryToolSpecStore(), allow_write=False)
    # 写路由根本没注册：这是「不暴露」而不是「暴露后拒绝」
    write_methods = {r.method for r in router.routes()} & {"POST", "PUT", "PATCH", "DELETE"}
    assert write_methods == set()


def test_list_reports_read_only_and_policy():
    store = MemoryToolSpecStore([_spec()])
    policy = BridgePolicy(allowed_hosts=("api.example.com",), allowed_methods=("GET",))
    router = tool_admin_routes(store, policy=policy)
    handler, _ = _route(router, "GET", "/_tools/api/specs")
    payload = json.loads(_call(handler, _req("GET", "/_tools/api/specs")).body)
    assert payload["writable"] is False
    assert payload["policy"]["allowed_hosts"] == ["api.example.com"]
    assert [s["tool_id"] for s in payload["specs"]] == ["crm.get_user"]
    # 仓库没实现 describe()：响应里不该凭空多一个字段
    assert "notice" not in payload


def test_store_describe_is_shown_as_notice():
    """仓库自带说明（可选能力）→ 响应多一个 notice；页面横幅按 textContent 渲染。"""

    class _ExplainingStore(MemoryToolSpecStore):
        def describe(self) -> str:
            return "新增接口会落到连接器「自定义接口」"

    router = tool_admin_routes(_ExplainingStore([_spec()]))
    handler, _ = _route(router, "GET", "/_tools/api/specs")
    payload = json.loads(_call(handler, _req("GET", "/_tools/api/specs")).body)
    assert payload["notice"] == "新增接口会落到连接器「自定义接口」"


def test_async_describe_is_awaited():
    class _AsyncExplain:
        async def list(self) -> list[HttpToolSpec]:
            return [_spec()]

        async def upsert(self, spec: HttpToolSpec) -> None:  # pragma: no cover - 未使用
            raise AssertionError("不应被调用")

        async def delete(self, tool_id: str) -> bool:  # pragma: no cover - 未使用
            raise AssertionError("不应被调用")

        async def describe(self) -> str:
            return "异步说明"

    router = tool_admin_routes(_AsyncExplain())
    handler, _ = _route(router, "GET", "/_tools/api/specs")
    payload = json.loads(_call(handler, _req("GET", "/_tools/api/specs")).body)
    assert payload["notice"] == "异步说明"



# ── 可写模式 ────────────────────────────────────────────────────────


def test_upsert_and_delete_roundtrip():
    store = MemoryToolSpecStore()
    router = tool_admin_routes(store, allow_write=True)
    post, _ = _route(router, "POST", "/_tools/api/specs")
    body = json.dumps(
        {"tool_id": "crm.create", "method": "POST", "url": "https://api.example.com/users",
         "parameters": {"name": {"type": "string"}}, "body_params": ["name"]}
    ).encode()
    response = _call(post, _req("POST", "/_tools/api/specs", body=body))
    assert response.status == 200
    assert [s.tool_id for s in store.list()] == ["crm.create"]

    delete, _ = _route(router, "DELETE", "/_tools/api/specs")
    removed = _call(delete, _req("DELETE", "/_tools/api/specs", query={"tool_id": "crm.create"}))
    assert removed.status == 200
    assert store.list() == []


def test_delete_missing_returns_404():
    router = tool_admin_routes(MemoryToolSpecStore(), allow_write=True)
    delete, _ = _route(router, "DELETE", "/_tools/api/specs")
    response = _call(delete, _req("DELETE", "/_tools/api/specs", query={"tool_id": "nope"}))
    assert response.status == 404


def test_invalid_json_returns_400():
    router = tool_admin_routes(MemoryToolSpecStore(), allow_write=True)
    post, _ = _route(router, "POST", "/_tools/api/specs")
    response = _call(post, _req("POST", "/_tools/api/specs", body=b"{not json"))
    assert response.status == 400


def test_policy_rejects_before_store():
    policy = BridgePolicy(allowed_hosts=("api.example.com",), allowed_methods=("GET",))
    store = MemoryToolSpecStore()
    router = tool_admin_routes(store, allow_write=True, policy=policy)
    post, _ = _route(router, "POST", "/_tools/api/specs")
    body = json.dumps(
        {"tool_id": "evil.post", "method": "POST", "url": "https://evil.example.net/x"}
    ).encode()
    response = _call(post, _req("POST", "/_tools/api/specs", body=body))
    assert response.status == 422
    assert store.list() == []  # 被拒的声明没有入库


# ── 存储 ────────────────────────────────────────────────────────────


def test_json_store_persists_across_instances(tmp_path: Path):
    path = tmp_path / "specs.json"
    first = JsonFileToolSpecStore(path)
    first.upsert(_spec())
    assert path.exists()

    second = JsonFileToolSpecStore(path)
    loaded = second.list()
    assert [s.tool_id for s in loaded] == ["crm.get_user"]
    assert loaded[0].required == ("id",)

    second.delete("crm.get_user")
    assert JsonFileToolSpecStore(path).list() == []


def test_json_store_survives_corrupt_file(tmp_path: Path):
    path = tmp_path / "specs.json"
    path.write_text("{broken", encoding="utf-8")
    store = JsonFileToolSpecStore(path)
    assert store.list() == []  # 损坏文件按空仓库继续，不让服务起不来
    store.upsert(_spec())
    assert [s.tool_id for s in JsonFileToolSpecStore(path).list()] == ["crm.get_user"]


# ── 端到端 + 安全 ───────────────────────────────────────────────────


def _asgi_get(app: Any, path: str) -> tuple[int, bytes]:
    """喂一次 GET 给 ASGI app，取回 (status, body)。"""

    class _Recorder:
        def __init__(self) -> None:
            self.status = 0
            self.body = b""

        async def __call__(self, message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                self.status = message["status"]
            elif message["type"] == "http.response.body":
                self.body += message.get("body", b"")

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    recorder = _Recorder()
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "headers": [],
        "query_string": b"",
        "state": {},
    }
    asyncio.run(app(scope, receive, recorder))
    return recorder.status, recorder.body


def test_mounted_app_serves_page_and_json():
    router = Router()
    router.get("/api/ping", lambda request: None)
    install_tool_admin(router, store=MemoryToolSpecStore([_spec()]))
    app = ApexHttpApp(router=router)

    for path, expect in (("/_tools", 200), ("/_tools/api/specs", 200)):
        status, _ = _asgi_get(app, path)
        assert status == expect, path


def test_async_store_served_through_stdlib_app():
    """标准库实现的面板入口同样认异步仓库：面板不因宿主是异步会话就用不了。"""

    class _AsyncStore:
        def __init__(self) -> None:
            self._specs = {_spec().tool_id: _spec()}

        async def list(self) -> list[HttpToolSpec]:
            return list(self._specs.values())

        async def upsert(self, spec: HttpToolSpec) -> None:
            self._specs[spec.tool_id] = spec

        async def delete(self, tool_id: str) -> bool:
            return self._specs.pop(tool_id, None) is not None

    assert isinstance(_AsyncStore(), AsyncToolSpecStore)

    router = Router()
    router.get("/api/ping", lambda request: None)
    install_tool_admin(router, store=_AsyncStore())
    app = ApexHttpApp(router=router)

    status, body = _asgi_get(app, "/_tools/api/specs")
    assert status == 200
    assert [s["tool_id"] for s in json.loads(body)["specs"]] == ["crm.get_user"]


# ── 零装配即见：create_asgi_app 默认挂面板 ──────────────────────────


def test_create_asgi_app_mounts_panel_without_any_assembly_code():
    """SDK 使用者不写任何装配代码，起服务就该看到 /_tools。"""
    from apexpilot.adapters.http import create_asgi_app

    router = Router()
    router.get("/api/ping", lambda request: None)
    create_asgi_app(router=router)

    assert "/_tools" in {r.path for r in router.routes()}


def test_create_asgi_app_can_disable_panel():
    from apexpilot.adapters.http import create_asgi_app

    router = Router()
    create_asgi_app(router=router, tool_admin=False)

    assert "/_tools" not in {r.path for r in router.routes()}


def test_create_asgi_app_uses_the_store_it_is_given():
    from apexpilot.adapters.http import create_asgi_app

    router = Router()
    create_asgi_app(router=router, tool_admin=MemoryToolSpecStore([_spec()]))

    handler, _ = _route(router, "GET", "/_tools/api/specs")
    payload = json.loads(_call(handler, _req("GET", "/_tools/api/specs")).body)
    assert [s["tool_id"] for s in payload["specs"]] == ["crm.get_user"]


def test_panel_is_not_public_unless_asked():
    """默认不进认证白名单：配了 auth 就说明在意谁能看，面板会暴露工具表。"""
    from apexpilot.adapters.http import create_asgi_app

    plain = create_asgi_app(router=Router())
    assert "/_tools" not in plain._public

    exposed = create_asgi_app(router=Router(), tool_admin_public=True)
    assert {"/_tools", "/_tools/api/specs"} <= set(exposed._public)


def test_html_is_static_and_never_interpolates_specs():
    """页面是静态常量：声明内容不进 HTML，只能经 fetch + textContent 呈现（防 XSS）。"""
    store = MemoryToolSpecStore(
        [_spec(description="<img src=x onerror=alert(1)>")]
    )
    router = tool_admin_routes(store)
    handler, _ = _route(router, "GET", "/_tools")
    served = handler(_req("GET", "/_tools")).body.decode("utf-8")
    assert served == ADMIN_HTML
    assert "onerror" not in served


@pytest.mark.parametrize("bad_prefix", ["_tools", "", "/"])
def test_invalid_prefix_rejected(bad_prefix: str):
    with pytest.raises(ValueError):
        tool_admin_routes(MemoryToolSpecStore(), prefix=bad_prefix)


# ── 认证白名单用的路径清单 ──────────────────────────────────────────


def test_tool_admin_paths_match_registered_routes():
    """白名单清单必须与真实注册的路由逐条对齐（``public_paths`` 是精确匹配）。"""
    for allow_write in (False, True):
        router = tool_admin_routes(MemoryToolSpecStore(), allow_write=allow_write)
        registered = {r.path for r in router.routes()}
        assert set(tool_admin_paths()) == registered


def test_tool_admin_paths_normalizes_prefix():
    """带尾斜杠的前缀归一化后与不带的一致（否则白名单永远命中不了）。"""
    assert tool_admin_paths("/tools/") == ("/tools", "/tools/api/specs")
    assert tool_admin_paths("/tools") == tool_admin_paths("/tools/")


@pytest.mark.parametrize("bad_prefix", ["tools", "", "/"])
def test_tool_admin_paths_rejects_invalid_prefix(bad_prefix: str):
    """前缀写错时直接报错，而不是返回一串永不命中的白名单条目。"""
    with pytest.raises(ValueError):
        tool_admin_paths(bad_prefix)
