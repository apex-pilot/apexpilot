"""ToolBridge 管理面板的 FastAPI 挂载入口（可选依赖）。

## 为什么单独一个模块

核心 ``apexpilot.gateway`` 必须能在**没装 fastapi** 的环境里 import（``dependencies = []``）。
本模块在模块级 import fastapi，因此只能由显式使用方导入——``tool_bridge/__init__``
不 re-export 它，否则 ``import apexpilot.gateway`` 会立刻要求安装 fastapi。

## 与标准库版的取舍

- ``tool_bridge.admin``：手写 Router + ``ApexHttpApp``，给「只有 ASGI、没装 fastapi」
  的嵌入式场景；
- 本模块：用 FastAPI 的 ``APIRouter`` / ``HTMLResponse`` / ``JSONResponse``，给常规服务。
  两者共用同一份 ``ADMIN_HTML`` 与声明序列化，行为一致，不存在两套校验。

## 用法

```python
from fastapi import FastAPI
from apexpilot.gateway.tool_bridge import JsonFileToolSpecStore
from apexpilot.gateway.tool_bridge.admin_fastapi import mount_tool_admin

app = FastAPI()
mount_tool_admin(
    app,
    store=JsonFileToolSpecStore("~/.apexpilot/tool_specs.json"),
    allow_write=True,          # 不传则只读
)
# 访问 http://localhost:8000/_tools
```

配了认证中间件时，``/_tools`` 会和其他路由一样先过认证；要公开就把它加进白名单，
但管理面板公开等于把工具表交给任何人。

## 仓库可以是异步的

``store`` 的方法可以返回协程（宿主只有异步 DB 会话时最自然）。处理函数统一
``await`` 返回值，同步仓库与异步仓库都能挂，宿主不需要自己桥接事件循环。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .admin import (
    ADMIN_HTML,
    ToolSpecStoreLike,
    _store_notice,
    call_store,
    spec_from_dict,
    spec_to_dict,
)
from .policy import BridgePolicy

__all__ = ("build_tool_admin_router", "mount_tool_admin")

DEFAULT_PREFIX = "/_tools"


def _error(status: int, code: str, message: str) -> JSONResponse:
    """与标准库版同形状的错误体：``{"error": {"code", "message"}}``。"""
    return JSONResponse(
        status_code=status, content={"error": {"code": code, "message": message}}
    )


def build_tool_admin_router(
    store: ToolSpecStoreLike,
    *,
    prefix: str = DEFAULT_PREFIX,
    allow_write: bool = False,
    policy: BridgePolicy | None = None,
    dependencies: Sequence[Any] = (),
) -> APIRouter:
    """构造 FastAPI 路由。``allow_write=False`` 时写路由不注册（404 而非 403）。

    :param dependencies: 挂在**面板所有路由**上的 FastAPI 依赖（``Depends(...)`` 列表）。
        管理面板是一条「能看到全部工具声明」的旁路，宿主常常需要额外把关
        —— 只允许本机访问、要求管理员身份、走自己的签名校验。
        这些策略属于宿主，SDK 不替你决定，但给你挂上去的位置。
    """
    if not prefix.startswith("/"):
        raise ValueError(f"prefix 必须以 / 开头，当前为 {prefix!r}")
    base = prefix.rstrip("/")

    router = APIRouter(tags=["tool-bridge"], dependencies=list(dependencies))

    @router.get(base, response_class=HTMLResponse, include_in_schema=False)
    def page() -> HTMLResponse:
        return HTMLResponse(ADMIN_HTML, headers={"cache-control": "no-store"})

    @router.get(f"{base}/api/specs")
    async def list_specs() -> JSONResponse:
        specs = await call_store(store.list)
        payload: dict[str, Any] = {
            "writable": allow_write,
            "policy": {
                "allowed_hosts": list(policy.allowed_hosts) if policy else [],
                "allowed_methods": list(policy.allowed_methods) if policy else [],
            },
            "specs": [spec_to_dict(spec) for spec in specs],
        }
        # 可选能力：仓库自带一句说明（如「新增会落到哪个连接器」），没有就不出现
        notice = await _store_notice(store)
        if notice:
            payload["notice"] = notice
        return JSONResponse(payload, headers={"cache-control": "no-store"})

    if not allow_write:
        return router

    @router.post(f"{base}/api/specs")
    async def upsert_spec(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except ValueError as exc:
            return _error(400, "invalid_json", str(exc))
        if not isinstance(payload, dict):
            return _error(400, "invalid_spec", "请求体必须是 JSON 对象")
        try:
            spec = spec_from_dict(payload)
        except ValueError as exc:
            return _error(400, "invalid_spec", str(exc))
        if policy is not None:
            try:
                policy.check(tool_id=spec.tool_id, method=spec.method, url=spec.url)
            except Exception as exc:  # noqa: BLE001 - 策略异常统一转 422
                return _error(422, "policy_rejected", str(exc))
        try:
            await call_store(store.upsert, spec)
        except ValueError as exc:
            # 仓库拒绝写入（宿主自有规则，例如「多个目标连接器时要指明落哪个」）
            return _error(400, "store_rejected", str(exc))
        count = len(await call_store(store.list))
        return JSONResponse({"spec": spec_to_dict(spec), "count": count})

    @router.delete(f"{base}/api/specs")
    async def delete_spec(tool_id: str = Query(..., min_length=1)) -> JSONResponse:
        if not await call_store(store.delete, tool_id):
            return _error(404, "not_found", f"工具 {tool_id} 不存在")
        count = len(await call_store(store.list))
        return JSONResponse({"removed": tool_id, "count": count})

    return router


def mount_tool_admin(
    app: FastAPI,
    *,
    store: ToolSpecStoreLike,
    prefix: str = DEFAULT_PREFIX,
    allow_write: bool = False,
    policy: BridgePolicy | None = None,
    dependencies: Sequence[Any] = (),
) -> APIRouter:
    """把管理面板装进已有的 FastAPI 应用，返回注册的路由（一行接入）。"""
    router = build_tool_admin_router(
        store,
        prefix=prefix,
        allow_write=allow_write,
        policy=policy,
        dependencies=dependencies,
    )
    app.include_router(router)
    return router
