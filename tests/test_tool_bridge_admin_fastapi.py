"""FastAPI 版管理面板：挂载、只读默认、写操作与策略拒绝。

在没装 fastapi 的环境里自动 skip（``pytest.importorskip``），保证 SDK 核心那批
不依赖 fastapi 的测试不受影响。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi import Depends, FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from apexpilot.gateway.tool_bridge import (  # noqa: E402
    BridgePolicy,
    HttpToolSpec,
    MemoryToolSpecStore,
)
from apexpilot.gateway.tool_bridge.admin_fastapi import (  # noqa: E402
    build_tool_admin_router,
    mount_tool_admin,
)


def _spec(tool_id: str = "crm.get_user") -> HttpToolSpec:
    return HttpToolSpec(
        tool_id=tool_id,
        method="GET",
        url="https://api.example.com/users/{id}",
        description="按 ID 查用户",
        parameters={"id": {"type": "string"}},
        required=("id",),
    )


def _client(store: MemoryToolSpecStore, **kwargs) -> TestClient:
    app = FastAPI()
    mount_tool_admin(app, store=store, **kwargs)
    return TestClient(app)


def test_page_and_read_only_list():
    client = _client(MemoryToolSpecStore([_spec()]))
    page = client.get("/_tools")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert "ToolBridge" in page.text

    listing = client.get("/_tools/api/specs").json()
    assert listing["writable"] is False
    assert [s["tool_id"] for s in listing["specs"]] == ["crm.get_user"]


def test_write_routes_absent_by_default():
    client = _client(MemoryToolSpecStore())
    # 只注册了 GET，写方法应得到 405（路径在、方法不在），而不是悄悄接受
    response = client.post("/_tools/api/specs", json={"tool_id": "x.y", "url": "https://a.b"})
    assert response.status_code == 405


def test_upsert_and_delete_roundtrip():
    store = MemoryToolSpecStore()
    client = _client(store, allow_write=True)

    created = client.post(
        "/_tools/api/specs",
        json={
            "tool_id": "crm.create",
            "method": "POST",
            "url": "https://api.example.com/users",
            "parameters": {"name": {"type": "string"}},
            "body_params": ["name"],
        },
    )
    assert created.status_code == 200
    assert [s.tool_id for s in store.list()] == ["crm.create"]

    deleted = client.delete("/_tools/api/specs", params={"tool_id": "crm.create"})
    assert deleted.status_code == 200
    assert store.list() == []


def test_invalid_json_returns_400():
    client = _client(MemoryToolSpecStore(), allow_write=True)
    response = client.post(
        "/_tools/api/specs",
        content=b"{not json",
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_json"


def test_policy_rejects_before_store():
    policy = BridgePolicy(allowed_hosts=("api.example.com",), allowed_methods=("GET",))
    store = MemoryToolSpecStore()
    client = _client(store, allow_write=True, policy=policy)
    response = client.post(
        "/_tools/api/specs",
        json={"tool_id": "evil.post", "method": "POST", "url": "https://evil.example.net/x"},
    )
    assert response.status_code == 422
    assert store.list() == []


def test_build_router_can_be_included_manually():
    app = FastAPI()
    app.include_router(build_tool_admin_router(MemoryToolSpecStore([_spec()])))
    client = TestClient(app)
    assert client.get("/_tools/api/specs").status_code == 200


@pytest.mark.parametrize("bad_prefix", ["_tools", ""])
def test_invalid_prefix_rejected(bad_prefix: str):
    with pytest.raises(ValueError):
        build_tool_admin_router(MemoryToolSpecStore(), prefix=bad_prefix)


# ── 异步仓库（宿主只有异步会话时） ──────────────────────────────────


class _AsyncStore:
    """只有协程方法的仓库：宿主用 async_sessionmaker 时就是这个形状。"""

    def __init__(self, specs: list[HttpToolSpec] | None = None) -> None:
        self._specs = {spec.tool_id: spec for spec in (specs or [])}
        self.calls: list[str] = []

    async def list(self) -> list[HttpToolSpec]:
        self.calls.append("list")
        return list(self._specs.values())

    async def upsert(self, spec: HttpToolSpec) -> None:
        self.calls.append("upsert")
        self._specs[spec.tool_id] = spec

    async def delete(self, tool_id: str) -> bool:
        self.calls.append("delete")
        return self._specs.pop(tool_id, None) is not None


def test_async_store_is_awaited_by_handlers():
    """同步仓库与异步仓库走同一条处理路径——不需要宿主自己桥接事件循环。"""
    store = _AsyncStore([_spec()])
    client = _client(store, allow_write=True)  # type: ignore[arg-type]

    listing = client.get("/_tools/api/specs").json()
    assert [s["tool_id"] for s in listing["specs"]] == ["crm.get_user"]

    created = client.post(
        "/_tools/api/specs",
        json={"tool_id": "crm.create", "method": "POST", "url": "https://api.example.com/users"},
    )
    assert created.status_code == 200
    assert created.json()["count"] == 2

    deleted = client.delete("/_tools/api/specs", params={"tool_id": "crm.create"})
    assert deleted.status_code == 200
    assert deleted.json()["count"] == 1
    assert store.calls == ["list", "upsert", "list", "delete", "list"]


def test_async_store_rejection_becomes_400():
    """仓库拒绝写入（宿主自有规则）应翻成 400，而不是 500 或「假装保存成功」。"""

    class _Rejecting(_AsyncStore):
        async def upsert(self, spec: HttpToolSpec) -> None:
            raise ValueError("需要指定落哪个连接器")

    client = _client(_Rejecting(), allow_write=True)  # type: ignore[arg-type]
    response = client.post(
        "/_tools/api/specs",
        json={"tool_id": "crm.create", "method": "POST", "url": "https://api.example.com/u"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "store_rejected"


# ── 宿主自带的把关依赖 ────────────────────────────────────────────


def test_host_dependencies_guard_every_route():
    """宿主可以把「只允许本机 / 要求管理员」挂到面板所有路由上。"""
    from fastapi import HTTPException

    def _deny() -> None:
        raise HTTPException(status_code=403, detail="nope")

    app = FastAPI()
    mount_tool_admin(
        app,
        store=MemoryToolSpecStore([_spec()]),
        allow_write=True,
        dependencies=[Depends(_deny)],
    )
    client = TestClient(app)
    assert client.get("/_tools").status_code == 403
    assert client.get("/_tools/api/specs").status_code == 403
    assert client.post("/_tools/api/specs", json={}).status_code == 403

