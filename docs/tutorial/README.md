# 从零做一个多智能体平台（OpsPilot 教程）

这是一条**顺序做完**的主线：17 章，每章结束时你手上都有一个能跑的东西，最后一章拼成
一个完整的多租户运维智能体平台。

和 [quickstart](../quickstart.md) 的分工：

| | 用途 | 怎么读 |
|---|---|---|
| **本教程** | 顺着做一遍，知道每件事在项目里怎么落地 | 从 01 开始，按顺序 |
| [quickstart](../quickstart.md) | 按能力查手册（鉴权怎么配、知识库怎么接） | 跳到需要的那节 |

同一个能力两边都会出现，但视角不同：这里讲「为什么现在需要它」，那里讲「它有哪些参数
和错误码」。**先做教程，需要细节时再回查。**

## 要做的项目

**OpsPilot**：多家客户共用的运维智能体平台。

- 客户在聊天框里描述故障，平台分头查日志、指标、变更记录，给出结论和建议；
- 涉及重启服务、改配置这类高危动作，**必须有人批准**才执行；
- 客户可以上传自己的运维手册，回答要引用手册原文；
- 平台定时巡检，异常主动推送；
- 客户能自己加检查项（插件），也能用自己的系统来调（A2A / OpenAPI / MCP）；
- 按用量计费，超配额要拦。

选这个题目不是为了「显得大」，而是因为这些需求**天然要求整套能力**：审批、沙箱、多租户、
计量都是业务逼出来的，不是为了让 SDK 所有模块都出场。

## 章节与能力覆盖

每章都标了它真正引入的能力——不是「顺便提一句」，是**代码里真的用上**。

| 章 | 标题 | 引入的 SDK 能力 | 章末你有 |
|---|---|---|---|
| [01](01-bootstrap.md) | 搭骨架 | `cli.doctor`、`Settings`、项目结构 | 能跑起来的空服务 |
| [02](02-first-agent.md) | 第一个 agent | `Agent`、`@tool`、`Message`、假 provider | 能调工具的 agent（不花钱） |
| [03](03-tools.md) | 三种工具来源 | `tool`、`tool_bridge`、`mcp.client` | 自己的工具 + HTTP 接口 + 外部 MCP |
| [04](04-models.md) | 接真模型 | `providers`（OpenAI 兼容 / Anthropic）、`ModelGateway`、`quota` | 真实回答 + 配额与记账 |
| [05](05-service.md) | 变成服务 | `create_asgi_app`、`Router`、统一响应、中间件链、幂等 | 可被 curl 调的服务 |
| [06](06-identity.md) | 身份、租户、限流 | `AuthGateway`、`Principal`、`tenant`、`ratelimit`、`policy_rules` | 多租户 + 越权拦截 |
| [07](07-knowledge.md) | 知识与记忆 | `knowledge.*`、`memory.*`、`compress`、`recall` | 会查手册、记得客户的助手 |
| [08](08-sessions.md) | 会话与断点 | `ChatService`、`SessionPool`、`checkpoint` | 多轮对话 + 任务可续跑 |
| [09](09-orchestration.md) | 多智能体编排 | `modules/app`（planner / supervisor / aggregate） | 分头查、汇总答 |
| [10](10-approval.md) | 人工审批 | `approval`、中断恢复 | 高危动作要批 |
| [11](11-schedule.md) | 定时与推送 | `modules/schedule`、`event.*`、`agentkit/stream` | 自动巡检 + 前端实时推送 |
| [12](12-sandbox.md) | 沙箱执行 | `sandbox`（能力矩阵 + 子进程） | 诊断脚本安全跑 |
| [13](13-surfaces.md) | 门面与通道 | `gateway.a2a`、`gateway.mcp`、`gateway.event`、`modules/connector` | 别的系统能调你，消息能进出 |
| [14](14-metering.md) | 计量与账单 | `kernel/metering`、`model.quota` | 按用量出账 |
| [15](15-plugins.md) | 插件化 | 插件 manifest、预检、`apex contract` | 客户自己能加检查项 |
| [16](16-mcp-replay.md) | MCP 客户端与回放 | `agentkit.mcp`、`agentkit/replay` | 用外部工具、CI 不花钱 |
| [17](17-launch.md) | 上线 | 上线检查表、五个常见坑 | 能上生产 |

### 全部能力的落点（含此前只有一行摘要的）

`sdk/docs/能力清单.md` 里有 9 项标着 `code`——有实现但只有一行摘要，没有用法页。
本教程把它们全部写进了正文：

| 能力 | 代码位置 | 本教程 |
|---|---|---|
| 多智能体编排 | `modules/app` | 09 |
| 审批 | `agentkit/approval` | 10 |
| 检查点 / 中断恢复 | `agentkit/checkpoint` | 08、10 |
| 定时任务 | `modules/schedule`、`kernel/scheduler.py` | 11 |
| 事件流（事件级重放） | `agentkit/stream` | 11 |
| 事件总线 / 对外事件流 | `kernel/event.py`、`gateway/event` | 13 |
| 连接器（入站去重 / 出站熔断） | `modules/connector` | 13 |
| 接口转工具 | `gateway/tool_bridge` | 03 |
| OpenAPI 生成与漂移检测 | `gateway/openapi` | 13 |
| 计量 | `kernel/metering` | 14 |
| 限流接入层 | `gateway/ratelimit` | 06 |
| 多租户接入层 | `gateway/tenant` | 06 |
| 持久化存储（SQLite） | `adapters/sqlite.py` | 17 |
| 可观测（日志 + trace） | `kernel/logging.py`、`kernel/trace.py` | 17 |

## 项目最终形态

```
opspilot/
  app.py                # 入口：路由 + 中间件 + create_asgi_app
  settings.py           # 配置（含 validate()）
  providers.py          # 模型装配：网关 + 配额
  tools/
    builtin.py          # 自己的工具
    bridge.py           # HTTP 接口 → 工具
    mcp.py              # 外部 MCP server → 工具
  agents/
    triage.py           # 分诊 agent（planner）
    investigator.py     # 查证 agent
    reporter.py         # 汇总 agent
  modules/              # 业务模块（可插件化）
    knowledge.py
    approvals.py
    patrol.py
  tapes/                # 回放磁带（CI 用）
  plugins/              # 客户自定义检查项
```

## 读之前

- 需要 Python 3.11+，会用 `async def` 和 `dataclass` 就够；
- 每章的代码都是**完整可运行**的片段，不是伪代码。跑不通就是文档的错；
- 章节之间有依赖：**建议 01→17 顺序做**。01-08 搭底座（会话、工具、身份、知识、断点），
  09-14 加生产必需能力（编排、审批、定时、沙箱、门面、计量），15-17 收尾（插件、回放、上线）。
  想跳读的话，每章开头的「前置」会写清需要哪些章完成；
- 遇到「为什么这样设计」的疑问，答案通常在 quickstart 对应小节或 `api/` 下。

## 进度自检

每章末尾都有一个「现在你的项目能做什么」，用一条命令验证。全部通过，你就有一个能上线的
多租户智能体平台——不是 demo，是真的能接客户的那种。

## 本书的断言在哪

书里出现的每一条「真实行为」（错误文案、边界值、默认值）都来自实跑。为了不让它们和代码
一起漂移，08–16 章的关键结论固化成了测试：

```bash
cd sdk && .venv/bin/python -m pytest tests/test_tutorial_acceptance.py -q
# 33 passed
```

改实现导致文档承诺的行为变了，这里会红。新增章节时，顺手在里面加一条断言。

## 一个完整的项目长什么样

学完 08–10 章后，`sdk/examples/ops_assistant/` 是一个把这些能力装在一起的最小项目：

```bash
cd sdk && PYTHONPATH=examples .venv/bin/python -m ops_assistant
```

它跑一次真实的处置流程：三个维度真查数据 → 汇总 → **停下来等审批** → 批准后恢复执行 →
第二次恢复被拒。不需要 API key，也不需要联网。
