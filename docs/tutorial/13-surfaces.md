# 13 三个门面：HTTP / A2A / MCP

## 本章目标

同一份业务逻辑，同时用三种协议对外提供服务，并且知道**各协议的行为差异在哪**。

**本章结束你有**：人用 HTTP 调、别的智能体用 A2A 调、Claude/Cursor 用 MCP 调，
三者共用同一个 agent 和同一套鉴权。

---

## 13.1 一份逻辑，三个门

| 门 | 调用方 | 交互模型 | 典型场景 |
|---|---|---|---|
| HTTP | 前端、脚本、网关 | 请求-响应 | 你自己的产品界面 |
| A2A | 另一个智能体 | 任务（长跑、可取消、可中断） | 跨厂商 agent 协作 |
| MCP | Claude / Cursor / IDE | 工具与资源清单 | 让外部 AI 直接用你的能力 |

三个门共用底下同一个 `Agent` / `App`。**不要为每个门写一份业务逻辑**——那样改一个
prompt 要改三处，而且三处的行为会慢慢分叉。

门面只做三件事：解析协议、认身份、调同一份逻辑。

除了这三个「别人调你」的门，本章还讲两个方向相反的通道：**事件流**（把运行过程推出去，
13.3）和**连接器**（把第三方平台的消息收进来、发出去，13.6）。它们的共同点是都不承载业务逻辑，
只负责搬运。

## 13.2 HTTP：你自己的门

```python
from apexpilot.adapters.http import create_asgi_app

app = create_asgi_app(agent=ops_agent, authenticator=my_auth)
```

第 06 章讲过这一层的 `Principal` / `Claims`。有两个选择：

| 做法 | 适合 |
|---|---|
| `create_asgi_app` | 标准形态，自带鉴权/会话/事件流 |
| 自己写 HTTP 层 | 已有网关、已有鉴权体系、只需要调 `agent.run()` |

选第二种时**鉴权仍然有用**——`agent.run()` 接的是 `Principal`，你自己从请求头解析出
身份构造 `Principal` 传进去就行。框架不强制你走它的 ASGI 层，但它强制你**显式给出身份**：
没有 `Principal` 就没有租户隔离、没法配额。

## 13.3 事件流：把运行过程推出去

前面两节的门都是「问一次答一次」。但 agent 跑 20 秒时，用户想知道「现在到哪一步了」——
这需要一条**能持续推**的出口。两个组件分工：

- `EventBus`（`apexpilot.kernel.event`）：**进程内**发布订阅，归属单个 app，没有模块级单例。
- `EventGateway`（`apexpilot.gateway.event`）：把它变成**对外 SSE 流**，带白名单与续推。

### 总线：publish 永不抛

```python
from apexpilot.kernel.event import EventBus

bus = EventBus("ops-assistant")

def on_paid(e): ...
def on_bad(e): raise RuntimeError("boom")

bus.subscribe("order.paid", on_paid)
bus.subscribe("order.paid", on_bad)
bus.subscribe("*", lambda e: print("审计:", e.type))     # 通配订阅

bus.publish("order.paid", {"order_id": "o-1"})
```

实测：

```text
收到: [('good', 'order.paid'), ('wildcard', 'order.paid')]
死信: [('bad', 'RuntimeError: boom')]
```

三条必须知道的行为：

1. **一个 handler 失败不拖垮别人，也不抛给发布方**。失败进 `bus.dead_letters()`，
   带 handler 名和错误；还能 `redeliver(max_attempts=3)` 重投，重投不成的标记 `exhausted`。
   理由很实际：**消费方的 bug 不该让下单主流程失败**。
2. **通配 `"*"`** 用于审计 / 调试侧统一观察全部事件。
3. **没配 store 时 `replay()` 返回空、`event.offset` 恒为 0**——「第几条事件」这个语义
   只存在于配了 store 的情况，别拿它当计数器。

### 两种事件：丢了要不要紧

```python
from apexpilot.kernel.event import EventKind

bus.publish("metrics.latency", {...}, kind=EventKind.TELEMETRY)   # 丢了无所谓
bus.publish("order.paid", {...}, kind=EventKind.DOMAIN)           # 丢不起
```

`TELEMETRY` 队列满时**丢最旧**；`DOMAIN` 队列满时**断开订阅者**，让它带 `Last-Event-ID`
回来补课。不声明 `kind` 时按主题前缀判定——已有代码一行都不用改。

只有两类，不按「命令 / 控制」再细分：多出来的枚举值没有对应行为分支，就是「声明了没人读」。

### 网关：白名单 + 续推

```python
from apexpilot.gateway.event.gateway import EventGateway

gateway = EventGateway(bus, allowed_topics=("order",))    # 前缀白名单
```

客户端拿到的是一段 SSE 字节流，直接写进 HTTP 响应即可：

```python
async for frame in gateway.stream(topics=("order.paid",), cursor=0):
    yield frame
```

实测一帧：

```text
event: event
data: {"type": "order.paid", "event_id": "...", "payload": {"order_id": "o-2"}}
```

三个边界：

- **发布时也校验白名单**，不是订阅时才过滤：

  ```text
  TopicNotAllowedError: 事件主题 'user.deleted' 不允许对外订阅（允许的前缀：['order']）
  ```

  发布就拒绝，漏一个就是泄露内部事件。
- **订阅可以比白名单更窄**：白名单 `("order",)`、订阅 `("order.paid",)` 时，
  `order.shipped` 不会推给这个订阅者。
- **`replay_available` 为 `False` 要如实告知客户端**（响应头 `x-event-replay: none`）：
  没有 store 就没法补课，别让客户端以为断线重连能拿到历史。

### 和 `on_event` 回调的区别

第 02 章的 `on_event` 是**单次运行内**的同步回调，跟着那次 `run()` 走，用完即弃。
`EventBus` 是**跨运行、跨请求**的通道：谁都能 publish，谁都能 subscribe，
挂上 store 还能断线补课。

一句话：**`on_event` 服务「这一次运行」，`EventGateway` 服务「这个产品的所有客户端」。**

## 13.4 A2A：给别的智能体用的门

A2A 的交互模型和 HTTP 完全不同：**它调用的不是一个函数，是一个任务**。

```python
from apexpilot.gateway.a2a import A2AServer, AgentCard, AgentSkill, MemoryTaskStore, TaskExecutor

card = AgentCard(
    name="ops-inspector",
    description="运维巡检与故障初判",
    skills=[
        AgentSkill(id="inspect", name="巡检", description="按维度检查服务健康度"),
    ],
)

server = A2AServer(card=card, executor=my_executor, store=MemoryTaskStore())
```

它只暴露三个方法：

```
A2A METHODS: ('message/send', 'tasks/get', 'tasks/cancel')
```

**为什么是任务而不是 RPC**：一次巡检可能跑几分钟。如果 `message/send` 直接等结果，
调用方要么超时、要么卡死。所以 A2A 立刻返回 `task_id`，调用方用 `tasks/get` 轮询，
不满意用 `tasks/cancel` 取消。

任务有六态，迁移是**单向**的（实测）：

```
canceled        -> []
completed       -> []
failed          -> []
input-required  -> ['canceled', 'failed', 'working']
submitted       -> ['canceled', 'completed', 'failed', 'working']
working         -> ['canceled', 'completed', 'failed', 'input-required']
```

两条要注意：

**三个终态（`canceled` / `completed` / `failed`）出不去。** 这是硬约束——已完成的
任务被「重新打开」会让调用方拿到矛盾的结论。要重跑就新建一个任务。

**只有 `working` 能进 `input-required`，且 `input-required` 能回到 `working`。**
这正是第 10 章审批的 A2A 表达：任务跑到一半需要人批，转成 `input-required` 挂着，
批完回到 `working`。如果你的审批流要跨厂商协作，走这条路径而不是轮询自己的数据库。

终态集合：`['canceled', 'completed', 'failed']`。

## 13.5 MCP：给外部 AI 用的门

MCP 有三种传输，共用一套协议核心：

```python
from apexpilot.gateway.mcp import MCPServer, mount_sse, mount_streamable, serve_stdio

server = MCPServer(name="ops", tools=[...], resources=[...])

serve_stdio(server)                       # 本地进程：Claude Desktop / Cursor 拉起你
mount_streamable(starlette_app, server)   # 远程：单端点，推荐的 HTTP 形态
mount_sse(starlette_app, server)          # 旧版 HTTP+SSE，兼容老客户端
```

| 传输 | 用在哪 | 注意 |
|---|---|---|
| `serve_stdio` | 本地工具，客户端拉子进程 | stdout 只能走协议，日志必须进 stderr |
| `mount_streamable` | 远程服务，单端点 | 新客户端首选 |
| `mount_sse` | 兼容老客户端 | 两段式连接，已在被取代 |

协议版本协商已内置，支持三个：

```
PROTOCOL_VERSIONS: ('2025-06-18', '2025-03-26', '2024-11-05')
LATEST: 2025-06-18
```

**暴露面由白名单控制**：`MCPServer` 只暴露你显式登记的能力（见第 5 章的 manifest 思路）。
别把「所有工具」默认挂上去——agent 的内部工具（比如 `restart_service`）暴露给外部 AI 是
事故级别的问题，而它看起来只是少写一个参数。

`serve_stdio` 有个具体坑：**stdout 是协议通道**。任何 `print()` 都会破坏 JSON-RPC 帧，
客户端表现是「连不上」或「解析错误」，而你的日志里一片正常。日志一律走 stderr。

## 13.6 连接器：让消息进出

前面四个门都是「你的服务对外」。但真实业务里消息常常是从**别人的平台**进来的：
飞书群、企业微信、邮件、工单系统。它们的共同问题不是协议差异，而是这三件事：

1. 同一条消息可能被投递两次（Webhook 重试是常态）
2. 对方挂了会把你拖死
3. 凭证要按通道分开管

`ConnectorService` 就是为这三件事准备的。

### 入站：重复投递不报错

```python
from apexpilot.modules.connector import ConnectorService, InboundMessage

connectors = ConnectorService()

msg = InboundMessage(channel="feishu", external_id="msg-1", text="你好")
first = connectors.receive(msg)      # accepted=True
again = connectors.receive(msg)      # duplicate=True
```

实测：

```text
首次: True 重复: True | key: feishu:msg-1
重复时带首次时间: True
```

关键约定：**重复投递返回 `duplicate=True`，不抛异常**。Webhook 重试是常态，
报错只会让对方继续重试，最后变成重试风暴。`external_id` 是幂等的唯一依据，
**重试时必须相同**——用你自己生成的 id 不行。

### 出站：三态熔断

```python
from apexpilot.modules.connector import OutboundMessage

class FeishuChannel:
    name = "feishu"
    async def send(self, message, *, headers):
        return "ext-123"          # 返回通道侧消息 id；None 也算成功

connectors.register(FeishuChannel())
result = await connectors.deliver("feishu", OutboundMessage(text="收到"))
```

失败不抛给你，而是放进返回值：

```text
第1次: ok=False attempts=1 code=channel_error
第2次: ok=False attempts=1 code=channel_error
第3次: ok=False attempts=0 code=circuit_open
复位后: attempts=1 code=channel_error
```

`attempts=0` 是关键信号：**请求根本没发出去**，不是通道又失败了一次——
它也不计一次通道失败，因为这不是通道的错。默认失败 3 次开 30 秒，可调：

```python
from apexpilot.modules.connector import CircuitBreaker

connectors = ConnectorService(circuit=CircuitBreaker(failure_threshold=2, open_seconds=30))
```

修好密钥后不用干等满 30 秒：`connectors.reset_circuit("feishu")` 立刻闭回去。

### 三个常见误用

**用自己生成的 id 做幂等键。** 重试时你会生成新 id，去重直接失效——必须用通道给的 `external_id`。

**在 `receive()` 里做重活。** 它只做去重标记（一次字典写入），应该立刻回 200，
把真正的处理丢进队列。

**把通道异常当配置错误。** 运行时故障走 `DeliveryResult(ok=False)`；
配置错误（通道没注册、名字重复）才抛 `UnknownChannelError` / `DuplicateChannelError`。
两者必须分开处理，否则监控会把「对方挂了」和「你配错了」混成一条告警。

## 13.7 三个门共同的鉴权点

三个门进来之后都要回答同一个问题：**你是谁**。答案统一是 `Principal`：

| 门 | 身份从哪来 |
|---|---|
| HTTP | 请求头 token → `Claims` → `Principal` |
| A2A | 调用方的 agent 身份 + 委托凭证 |
| MCP | 客户端配置里的凭证 |

三条原则：

1. **门面解析身份，业务层只消费 `Principal`**。业务代码里不该出现 `request.headers`；
2. **匿名显式标出**（`is_anonymous=True`），而不是靠 `subject_id` 为空来判断——后者
   在构造期就被拦了，你根本拿不到一个空 subject 的 `Principal`；
3. **三个门的身份口径要一致**。同一个 `subject_id` 从 HTTP 和 A2A 进来，配额和权限必须
   是同一份，否则「A2A 那条路上配额是另算的」这种事没人会发现，直到账单对不上。

## 13.8 该开几个门

不是越多越好。每多一个门，就多一个需要鉴权、限流、审计的入口：

| 你的客户是谁 | 开哪些 |
|---|---|
| 只有自己的前端 | HTTP |
| 前端 + 外部 AI 客户端 | HTTP + MCP |
| 要和其他厂商的 agent 协作 | + A2A |
| 内部 CLI 工具 | stdio MCP 就够，不用起服务 |

## 13.9 现在你的项目能做什么

- 同一份 agent 逻辑，三个协议入口，鉴权口径统一；
- A2A 任务可长跑、可轮询、可取消、可因审批中断；
- MCP 三传输齐备，暴露面白名单控制；
- 运行过程能实时推给前端（事件流），断线还能按 offset 补课；
- 第三方平台的消息能收能发：入站去重、出站熔断，不用自己造一遍；
- 知道每个门的行为差异，不会在 A2A 上等同步返回。

> 🧪 **可以点着看**：`cd workbench && npm run dev` → 「使用方案」→ **⑤ 消息进出与事件推送**

## 下一章

三个门都开了，**进来的每个人都在花钱**。一个租户半夜跑了 200 万 token，你第二天才从
云厂商账单上看到——这中间没有任何一处拦过。下一章做计量和配额。
👉 [14 计量与账单](14-metering.md)
