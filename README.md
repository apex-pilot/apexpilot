# ApexPilot Framework

**开箱即用的 Python Agent 框架。** 一个进程里可以创建多个互不干扰的 agent 应用，不装 fastapi 也能跑。

```python
from apexpilot.kernel import Settings, create_app

a = create_app(Settings(app_name="a", env="test"))
b = create_app(Settings(app_name="b", env="test"))
print(a.ctx.app_id, b.ctx.app_id)   # a-3f2c1d9b7a01 b-8e4d5c6a1b02
```

核心包的 `dependencies = []`：**装它本身不需要先装任何第三方库**。
模型网关底座、向量库、数据库驱动这些能力型依赖放在 extras 里，按需安装。
反过来不设限：**任何一层实现上需要第三方库，都可以直接引入**。

---

## 为什么用它

**装完就能跑，不用先搭基础设施。** 没有 Redis、没有 Postgres、没有消息队列也能启动一个完整应用。需要多副本共享时再按需装 `apexpilot-framework[postgres]` / `[mysql]`——不装就走进程内实现。Redis 不设 extra：限流、租户这类需要共享存储的地方，由宿主自己注入异步客户端。

**一个进程跑多个应用，彼此不串。** 事件、工具、策略、队列、会话池、模型缓存都跟着 app 实例走。没有模块级单例、没有 `_registry = {}`、import 不带副作用。宿主进程里能安全地并排放多个租户。

**嵌入优先。** 未安装 fastapi 时 `App.router is None`，业务照常跑；要 HTTP 时 `pip install apexpilot-framework[http]` 再加。

**能力不是自称的。** 94 份 manifest 每份都声明输入输出与错误路径，配套一个**能真跑的面板**。契约测试会拦住"只写了 happy path"的条目——标了可用就必须能点开跑通。

---

## 安装

```bash
pip install apexpilot-framework
```

装上就有 `apex` 命令（纯标准库实现，无额外依赖）：

```bash
apex version                  # 版本与宿主 ABI
apex doctor                   # 环境自检；有失败项退出码 1
apex init .                   # 生成一个立刻能跑的最小项目（不联网、不要 Key）
apex plugin new user_profile  # 插件脚手架（manifest + 装配入口 + 契约测试）
apex contract ./user_profile  # 插件契约检查，全绿才算合规
```

`apex doctor` 查的都是"装错了才发现"的事：Python 版本、是从源码目录还是 site-packages 加载、ABI 声明是否自洽、可选能力（`[http]`）装没装。

---

## 能力全景

94 份 manifest，按 18 个模块组织。完整清单与状态见 [能力总览](docs/README.md)（由 manifest 生成，不手工维护第二份）。

| 模块 | 内容 |
|---|---|
| `kernel` | 应用工厂、事件总线、追踪、策略、RBAC、审计、指标、存储、调度、插件、ABI |
| `agentkit` | Agent 循环、工具调用、引擎与图、检查点、审批中断、上下文压缩、记忆召回、重放、沙箱、MCP |
| `gateway` | HTTP 接入、认证、限流、租户、A2A、MCP、JSON-RPC、工具桥 |
| `adapters` | 嵌入、向量库、记忆存储、会话池、HTTP、SQLite、关系库 |
| `modules` | 知识库、记忆、对话、连接器、定时、应用装配 |
| `providers` | OpenAI 兼容、Anthropic |
| `cli` / `contract` | 命令行、插件契约检查 |

几个值得单独说的：

- **沙箱**支持进程内、子进程、Docker、microVM 四种后端，签名一致，`capabilities()` 如实报告"这一个到底防住了什么"。出口网关 `EgressPolicy` 默认拒绝，白名单放行。
- **记忆**有 TTL、跨 scope 召回；**知识库**有 BM25 + 向量两路召回与 RRF 融合，embedding 可换真语义实现。
- **MCP** 支持 stdio 与 Streamable HTTP，含 OAuth 2.1（PKCE）。

---

## 两种 HTTP 入口，面板怎么挂

框架有两个建 HTTP 服务的入口，用途不同，**管理面板的挂法也不同**。这是唯一需要记的差别。

### `create_asgi_app`：自己写服务

面向"写一个服务跑起来"的使用方，返回可直接交给 uvicorn 的 ASGI 应用。
**ToolBridge 的接口声明管理页（`/_tools`）默认已经挂上，零装配**：

```python
from apexpilot.adapters.http import Response, Router, create_asgi_app

router = Router()
router.get("/healthz", lambda request: Response.json({"ok": True}))

app = create_asgi_app(router=router)
```

```bash
uvicorn main:app --port 8000
# 打开 http://localhost:8000/_tools —— 接口声明的查看、登记、注销都在这一页
```

| 传什么 | 行为 |
|---|---|
| 不传（默认 `True`） | 挂只读面板，仓库在内存里（零 IO、重启即空） |
| `tool_admin=JsonFileToolSpecStore("~/.apexpilot/tool_specs.json")` | 换成文件仓库，跨重启保留 |
| `tool_admin=False` | 完全不挂，路由表里根本没有 `/_tools` |
| `tool_admin_public=True` | 把面板路径放进认证白名单 |

（`JsonFileToolSpecStore` 从 `apexpilot.gateway.tool_bridge` 导入；也可以传任何实现
`ToolSpecStore` 协议的对象，落 SQLite、DB 都行。）

写操作（`POST` / `DELETE`）默认**根本没有注册**，请求得到 404/405 而不是"先暴露再拒绝"。
要开写就自己用 `install_tool_admin(router, store=..., allow_write=True)`，并自行加认证。

`tool_admin_public` 默认 `False`：没配 `auth` 时面板本来就可见；配了 `auth` 说明你在意谁能看，
而面板会暴露"这个服务挂了哪些工具"，不该默认公开。

### `create_app`：嵌入式内核

面向"把框架嵌进已有进程"的使用方。装了 `[http]` 才有 `App.router`（一个 FastAPI 实例）。
内核**不会**自动挂业务面板——kernel 被架构约束钉住，不允许 import `gateway`。

要挂就自己接一行（注意 `mount_tool_admin` **只从子模块导出**，因为它模块级 import fastapi，
放进 `__init__` 会让不装 fastapi 的人也用不了 `tool_bridge`）：

```python
from apexpilot.gateway.tool_bridge import JsonFileToolSpecStore
from apexpilot.gateway.tool_bridge.admin_fastapi import mount_tool_admin
from apexpilot.kernel import Settings, create_app

app = create_app(Settings(app_name="my-app", env="prod"))
mount_tool_admin(app.router, store=JsonFileToolSpecStore("~/.apexpilot/tool_specs.json"))
```

`mount_tool_admin` 收 FastAPI 或它的 `router`，走 `include_router`。要不要公开、要不要认证、
要不要开写，都由你决定——框架不替宿主的部署形态做决定。

### 仓库可以是异步的

真实宿主的仓库常常只有异步会话（FastAPI + `async_sessionmaker` 最典型）。协议只约束
「有 `list` / `upsert` / `delete` 三个方法」，**不约束它们是不是协程**——面板统一 `await`
返回值，同步实现和异步实现都能挂：

```python
class SqlToolSpecStore:            # 宿主自己的实现，方法全是 async
    async def list(self): ...
    async def upsert(self, spec): ...
    async def delete(self, tool_id): ...

mount_tool_admin(app, store=SqlToolSpecStore())     # 不用改任何调用方式
```

为什么不让宿主自己桥接（线程里 `asyncio.run` / `run_coroutine_threadsafe`）：异步引擎的
连接绑定事件循环，换个线程或新循环再取池化连接会抛 `Future attached to a different loop`；
而桥接本身还要额外阻塞一个线程去等主循环。把这一层 `await` 放在面板里，比每个宿主各写一遍安全。

### 宿主自己把关

管理面板等于「这个服务挂了哪些工具」的清单，宿主经常需要额外设防。FastAPI 入口可以挂
依赖（写在 `Depends` 里，对面板**所有**路由生效，含页面本身）：

```python
from fastapi import Depends, HTTPException

def only_loopback(request: Request) -> None:
    if request.client.host not in ("127.0.0.1", "::1"):
        raise HTTPException(403, "工具面板只允许本机访问")

mount_tool_admin(app, store=store, allow_write=False, dependencies=[Depends(only_loopback)])
```

### 实际案例：server 怎么接的

本仓库的宿主（`server/`）就是按上面这套接的，可以直接照抄：

| 文件 | 做的事 |
|---|---|
| `server/connectors/tool_spec_store.py` | 异步仓库：读写 `connector_configs.config["tools"]`，与 dashboard 同一数据源；落点不明确时自动建「自定义接口」连接器，并实现 `describe()` 在页面横幅说明落点 |
| `server/connectors/tool_admin.py` | 挂载 `/_tools`：默认仅本机、写开关、写后 `reload_one` 让工具立刻生效；启动日志打印地址 |
| `server/application/routers.py` | 装配处一行 `mount_tool_admin_panel(app)` |

启动时会打出这样一行，用户不必知道路由表长什么样：

```
[INFO] ToolBridge 管理面板：http://127.0.0.1:8900/_tools（可写，仅本机）
```

其中两条取舍值得参考：**写入前按目标连接器的策略校验**（否则重载时被静默跳过，页面显示
"保存成功"但工具根本不存在）；**写后重载失败只告警**（数据已落库，不能报保存失败）。

> **为什么不让 `create_app` 也自动挂**：那需要在 kernel 里 import `gateway`，而
> `tests/test_no_side_effect.py` 用源码扫描钉住「kernel 不得依赖上层业务包」。
> 这条约束的价值大于少写一行装配代码。

---

## 它不做什么

框架的边界和能力同样重要。以下明确**不做**，请由宿主实现（多数已写进对应 manifest 的 `notDoing`）：

| 不做 | 为什么 |
|---|---|
| 账号体系、组织模型 | 与具体产品强绑定，框架无从通用 |
| 计费与配额结算 | 需要真实商业规则 |
| 长任务执行队列 | 绑定部署形态（Celery / K8s Job），做进框架必然与宿主冲突 |
| 资产版本管理、文件上传链路 | 属于产品形态 |
| 学习型检索融合、记忆自动抽取的准确率保证 | 需要标注数据或模型，且失败是静默的 |

需要这些时，用协议接进来：`TokenVerifier`、`RelationalStore`、`EmbeddingProvider`、`QueryRewriter` 等都是协议，实现由你提供。

---

## 在线试用

[http://sdk.itstudy.vip/](https://sdk.itstudy.vip) —— 每个能力都能点开真跑一次，看到真实返回，不是录屏也不是 mock。

有副作用的端点（插件安装、子进程探测、模型配置写入）在演示站上被禁用，那里会明确告诉你原因。

---

## 文档

- **[系统教程](docs/tutorial/README.md)** —— 从零做一个多智能体平台，17 章顺序做完
- **[能力总览](docs/README.md)** —— 78 项能力的状态与签名（生成物）
- **[API 参考](docs/api/index.md)** —— 按模块索引

---

## 质量门禁

```bash
./scripts/ci.sh    # ruff → pytest → 构建 wheel → 全新 venv 只装 wheel 跑冒烟
```

后两步刻意离开源码树执行：`pytest` 走 `pythonpath=src`，源码能跑不代表装出来的包能跑。打包漏子包、漏 `py.typed`、依赖漏声明这类问题只有在这一步才暴露。

workbench 侧另有 `npm run docs:check`：校验文档与 manifest 是否漂移、能力矩阵与实现是否双向对齐。

---

## 开发

见 [CONTRIBUTING.md](CONTRIBUTING.md) —— 目录职责、删除后果、开发约束与提交流程。

## License

[MIT](LICENSE)
