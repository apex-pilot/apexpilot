# 01 搭骨架

## 本章目标

一个**能跑起来的空服务**：`curl localhost:8000/healthz` 返回 `{"status":"ok"}`。
没有 agent，没有模型，没有业务。

为什么值得单独一章：后面 16 章都会往这个骨架上加东西。骨架一开始搭歪（配置散在代码里、
路由和内核混在一起、每个模块自己 `mkdir`），加到第 10 章就得推倒重来。

**本章结束你有**：一个能启动、能自检、目录结构正确的空壳。

---

## 1.1 装 SDK

```bash
# 用 uv（推荐，快）
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python -e "/path/to/sdk/apexpilot-framework[dev,http]"
uv pip install --python .venv/bin/python uvicorn

# 或者标准 venv
python3.11 -m venv .venv
./.venv/bin/pip install -e "/path/to/sdk/apexpilot-framework[dev,http]"
./.venv/bin/pip install uvicorn
```

`uvicorn` **不由 SDK 安装**：`create_asgi_app` 产出的是标准 ASGI callable，用什么 server
跑是你的选择（uvicorn / hypercorn / 你自己的）。这里用 uvicorn 只是因为最常见。

两个 extras 的意思：

| extra | 装什么 | 什么时候要 |
|---|---|---|
| `[http]` | fastapi | 你要跑 HTTP 服务（OpsPilot 要，所以现在装） |
| `[dev]` | ruff、pytest | 你要跑自检和测试 |

核心包本身**不装任何第三方库**——模型调用、工具、图执行、知识库的默认实现都只用标准库。这是故意的：
一个嵌到别人服务里的框架，不该强迫对方升级 8 个包。

## 1.2 自检：先确认装对了

```bash
./.venv/bin/apex doctor
```

十项检查，**作为使用方只盯前两项**：

| 检查 | 想确认什么 |
|---|---|
| 安装形态 | 从 `site-packages` 加载，还是在跑仓库源码。交付前必须是前者 |
| HTTP 能力 `[http]` | 没装 fastapi 时 HTTP 接入不可用，但核心仍能跑 |

其余几项（ABI 声明、保留期审计、可选能力就绪）是框架自检，装对了自然全绿。

失败时退出码是 1，可以直接写进 CI。要机器可读：

```bash
./.venv/bin/apex doctor --json
```

## 1.3 建项目结构

```bash
mkdir -p opspilot/{tools,agents,modules} && cd opspilot
```

```
opspilot/
  __init__.py
  settings.py        # 配置：一个实例的全部可变项
  app.py             # 入口：内核 + 路由 + ASGI
  tools/             # 工具（第 3 章开始填）
  agents/            # agent 定义（第 2 章开始填）
  modules/           # 业务模块（第 7 章开始填）
```

`settings.py` 和 `app.py` 分开不是洁癖：第 17 章上线时，你需要在不改代码的前提下
用环境变量切换 `env` / 日志级别 / 数据库地址。配置混在入口里，到那一步就得动手术。

## 1.4 `settings.py`：配置只在一个地方

```python
"""OpsPilot 配置。所有可变项集中在这里，别散到各模块。"""

from __future__ import annotations

import os

from apexpilot.kernel import Settings


def load_settings() -> Settings:
    """从环境变量读配置，并 fail-fast 校验。

    ``validate()`` 是必须调的：它把「env=prod 却开了 debug」「isolation=shared
    却没声明 tenant_isolation」这类组合错误一次性报出来，而不是等到第一条请求
    才炸。
    """
    return Settings(
        app_name="opspilot",
        env=os.environ.get("OPSPILOT_ENV", "dev"),
        debug=os.environ.get("OPSPILOT_DEBUG", "0") == "1",
        log_level=os.environ.get("OPSPILOT_LOG_LEVEL", "INFO"),
    ).validate()
```

`Settings` 是不可变的 dataclass：`app_name` 必填，`env` / `debug` / `log_level` 有默认值，
`env=prod` 时 `debug` 必须为 `False`。**在构造期就炸**，比在线上炸便宜得多。

## 1.5 `app.py`：内核与 HTTP 是两层

```python
"""OpsPilot 服务入口。

两层结构，别合并：

- **内核**（``create_app``）：AppContext、模块注册表、工具注册表、插件。不启动服务、
  不连库；
- **HTTP**（``create_asgi_app``）：路由、鉴权、中间件。它只是内核外面的一层壳。

分开的好处在第 6 章会体现：同一个内核可以挂 HTTP，也可以挂 MCP server 或 A2A，
还可以在 CLI 里直接调。
"""

from __future__ import annotations

from apexpilot.adapters.http import Response, Router, create_asgi_app
from apexpilot.kernel import create_app

from opspilot.settings import load_settings


# 1) 内核
app = create_app(load_settings())
app.startup()

# 2) 路由
router = Router()


async def healthz(request):
    """健康检查。运维平台自己的探活，必须不需要鉴权。"""
    return Response.json({"status": "ok", "app": "opspilot", "env": app.ctx.settings.env})


router.get("/healthz", healthz)          # 注意：两参数方法，不是装饰器

# 3) 包成 ASGI。state=app.ctx 之后，handler 里用 request.app_state 就能拿到内核
asgi = create_asgi_app(
    router=router,
    state=app.ctx,
    public_paths=("/healthz",),          # 探活不能要 token，否则 K8s 会一直判你挂
)
```

三个容易踩的点，现在记下来省事：

- **`router.get` / `router.post` 不是装饰器**，是 `(path, handler)` 两参数方法。写成
  `@router.post("/chat")` 会直接 `TypeError`；
- **handler 必须返回 `Response`**，返回 dict 会 `TypeError`。这是刻意的：猜着序列化一次，
  就是给调用方一个形状不对的 JSON；
- **`public_paths` 里的路径拿不到 `request.principal`**。别把业务端点加进去。

## 1.6 跑起来

```bash
./.venv/bin/uvicorn opspilot.app:asgi --port 8000
```

```bash
curl -s localhost:8000/healthz
# => {"status": "ok", "app": "opspilot", "env": "dev"}
```

## 1.7 现在你的项目能做什么

```bash
./.venv/bin/uvicorn opspilot.app:asgi --port 8000 &
curl -s localhost:8000/healthz | grep -q '"status": "ok"' && echo "OK"
```

- 能启动、能自检、健康检查不需要鉴权；
- 内核与 HTTP 分成两层，后面挂模块和协议不用改入口；
- 配置集中在一个文件，并且**在启动时就校验过**。

> 🧪 **可以点着看**：`cd workbench && npm run dev` → 「使用方案」→ **① 最小可用对话**

## 下一章

现在这个服务对任何请求都只会返回 healthz。下一章让它在进程里跑起一个真正的 agent 循环
——用假模型，不花钱、不联网，先证明「循环能走、工具能调」这两件事。
👉 [02 第一个 agent](02-first-agent.md)
