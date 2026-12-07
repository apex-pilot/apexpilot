# ApexPilot Framework

**零第三方依赖的 Python Agent 框架。** 一个进程里可以创建多个互不干扰的 agent 应用，不装 fastapi 也能跑。

```python
from apexpilot.kernel import Settings, create_app

a = create_app(Settings(app_name="a", env="test"))
b = create_app(Settings(app_name="b", env="test"))
print(a.ctx.app_id, b.ctx.app_id)   # a-3f2c1d9b7a01 b-8e4d5c6a1b02
```

核心包的 `dependencies = []`。不是"依赖很少"，是**一个都没有**。

---

## 为什么用它

**装完就能跑，不用先搭基础设施。** 没有 Redis、没有 Postgres、没有消息队列也能启动一个完整应用。需要多副本共享时再按需装 `apexpilot-framework[redis]` / `[postgres]` / `[mysql]`——不装就一直零依赖。

**一个进程跑多个应用，彼此不串。** 事件、工具、策略、队列、会话池、模型缓存都跟着 app 实例走。没有模块级单例、没有 `_registry = {}`、import 不带副作用。宿主进程里能安全地并排放多个租户。

**嵌入优先。** 未安装 fastapi 时 `App.router is None`，业务照常跑；要 HTTP 时 `pip install apexpilot-framework[http]` 再加。

**能力不是自称的。** 78 项能力每一项都有 manifest 声明输入输出与错误路径，配套一个**能真跑的面板**。契约测试会拦住"只写了 happy path"的条目——标了可用就必须能点开跑通。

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

`apex doctor` 查的都是"装错了才发现"的事：Python 版本、是从源码目录还是 site-packages 加载、ABI 声明是否自洽、kernel 里有没有混进第三方 import。

---

## 能力全景

78 项能力，按 17 个模块组织。完整清单与状态见 [能力总览](docs/README.md)（由 manifest 生成，不手工维护第二份）。

| 模块 | 内容 |
|---|---|
| `kernel` | 应用工厂、事件总线、追踪、策略、RBAC、审计、指标、存储、调度、插件、ABI |
| `agentkit` | Agent 循环、工具调用、引擎与图、检查点、审批中断、上下文压缩、记忆召回、重放、沙箱、MCP |
| `gateway` | HTTP 接入、认证、限流、租户、A2A、MCP、OpenAPI、JSON-RPC、工具桥 |
| `adapters` | 嵌入、向量库、记忆存储、会话池、HTTP、SQLite、Redis、关系库 |
| `modules` | 知识库、记忆、对话、连接器、定时、应用装配 |
| `providers` | OpenAI 兼容、Anthropic |
| `cli` / `contract` | 命令行、插件契约检查 |

几个值得单独说的：

- **沙箱**支持进程内、子进程、Docker、microVM 四种后端，签名一致，`capabilities()` 如实报告"这一个到底防住了什么"。出口网关 `EgressPolicy` 默认拒绝，白名单放行。
- **记忆**有 TTL、跨 scope 召回；**知识库**有 BM25 + 向量两路召回与 RRF 融合，embedding 可换真语义实现。
- **MCP** 支持 stdio 与 Streamable HTTP，含 OAuth 2.1（PKCE）。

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
