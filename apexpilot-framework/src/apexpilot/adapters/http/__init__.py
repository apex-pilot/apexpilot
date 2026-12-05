"""HTTP 接入层：可挂载的 ASGI 应用。

零依赖（手写 ASGI），可被 uvicorn 直接跑，也可挂到 FastAPI/Starlette：

```python
from fastapi import FastAPI
from apexpilot.adapters.http import create_asgi_app, Router

app = FastAPI()
app.mount("/apex", create_asgi_app(router=router, auth=gateway))
```
"""

from __future__ import annotations

from .app import ApexHttpApp, create_asgi_app, map_error
from .router import Route, Router
from .types import Request, Response

__all__ = (
    "ApexHttpApp",
    "Request",
    "Response",
    "Route",
    "Router",
    "create_asgi_app",
    "map_error",
)
