"""HTTP 接入层：可挂载的 ASGI 应用。

零依赖（手写 ASGI），可被 uvicorn 直接跑，也可挂到 FastAPI/Starlette：

```python
from fastapi import FastAPI
from apexpilot.adapters.http import create_asgi_app, Router

app = FastAPI()
app.mount("/apex", create_asgi_app(router=router, auth=gateway))
```

需要中间件链时两种挂法都行：

```python
from apexpilot.adapters.http import build_default_chain, create_asgi_app

asgi = create_asgi_app(router=router, auth=gateway)
asgi = build_default_chain(asgi, auth=gateway, public_paths={"/healthz"})
```
"""

from __future__ import annotations

from .app import ApexHttpApp, create_asgi_app, map_error
from .middleware import (
    LAYER_ORDER,
    AuditMiddleware,
    CORSMiddleware,
    IdempotencyMiddleware,
    IdentityMiddleware,
    Layer,
    LayerMiddleware,
    MiddlewareChain,
    QuotaMeterMiddleware,
    RateLimitMiddleware,
    TenantContextMiddleware,
    TraceContextMiddleware,
    UnifiedResponseMiddleware,
    build_default_chain,
    execution_order,
)
from .router import Route, Router
from .types import Request, Response
from .websocket import (
    CLOSE_INTERNAL_ERROR,
    CLOSE_MESSAGE_TOO_BIG,
    CLOSE_NORMAL,
    CLOSE_POLICY_VIOLATION,
    FrameReader,
    WebSocket,
    WebSocketApp,
    WebSocketAuth,
    WebSocketDisconnected,
    WebSocketError,
    WebSocketRouter,
    accept_key,
    decode_frame,
    encode_frame,
)

__all__ = (
    "CLOSE_INTERNAL_ERROR",
    "CLOSE_MESSAGE_TOO_BIG",
    "CLOSE_NORMAL",
    "CLOSE_POLICY_VIOLATION",
    "LAYER_ORDER",
    "FrameReader",
    "WebSocket",
    "WebSocketApp",
    "WebSocketAuth",
    "WebSocketDisconnected",
    "WebSocketError",
    "WebSocketRouter",
    "accept_key",
    "ApexHttpApp",
    "AuditMiddleware",
    "CORSMiddleware",
    "IdempotencyMiddleware",
    "IdentityMiddleware",
    "Layer",
    "LayerMiddleware",
    "MiddlewareChain",
    "QuotaMeterMiddleware",
    "RateLimitMiddleware",
    "Request",
    "Response",
    "Route",
    "Router",
    "TenantContextMiddleware",
    "TraceContextMiddleware",
    "UnifiedResponseMiddleware",
    "build_default_chain",
    "create_asgi_app",
    "decode_frame",
    "encode_frame",
    "execution_order",
    "map_error",
)
