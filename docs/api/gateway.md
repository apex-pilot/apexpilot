<!-- 本文件由 sdk/workbench/scripts/gen-docs.mjs 从 sdk/workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# gateway

共 8 项：可用 8。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [A2A 智能体间协议（服务端）](#gatewaya2a) | 可用 | 让别的智能体来调你——`AgentCard` 声明能力（skills / 输入输出模态 / 是否支持流式），`message/send` 建任务，`tasks/get` 查状态，`tasks/cancel` 取消。任务走六态状态机（submitted / working / input-required / completed / failed / canceled），`input-required` 用来向调用方要补充信息。三个方法都是标准 JSON-RPC 2.0，复用与 MCP 同一份信封实现。 |
| [幂等（同键只执行一次）](#gatewayidempotency) | 可用 | 带 `Idempotency-Key` 头的写请求（POST/PUT/PATCH）在进程内只执行一次：首个请求执行并缓存结果，后续同键请求直接重放，响应头标 `x-idempotent-replay: true`。并发同键的后来者等首个结果；等不到回 409 而不是再执行一遍。 |
| [中间件链（10 层固定序）](#gatewaymiddleware-chain) | 可用 | 十条槽位按 ADR-008 固定顺序装配：Trace / SubdomainPreview（留槽）/ CORS / Idempotency / Identity / TenantContext / QuotaMeter / RateLimit / Audit / UnifiedResponse。没装的槽位直接跳过，装了的层顺序不可能被传入顺序改掉。 |
| [OpenAPI 生成与漂移检测](#gatewayopenapi) | 可用 | 从路由注册表与真实 ASGI 路由生成 OpenAPI 文档，逐项比对声明与实现，报告新增 / 缺失 / 冲突的操作，并把每次变更记成 ChangeEntry。 |
| [限流接入层（分路由令牌桶）](#gatewayratelimit) | 可用 | 可替换桶存储的令牌桶限流器，按路由与方法配规则、按主体分桶，返回放行与否、剩余额度与重试等待时间。挂在十层中间件链的 RateLimit 槽位上。存储与判定各有同步与异步两份：宿主用 redis.asyncio 这类异步客户端时走 AsyncBucketStore + AsyncRateLimitService，规则选择与键计算两份共用同一实现。 |
| [多租户接入层（解析 / 目录 / 隔离前缀）](#gatewaytenant) | 可用 | 从凭证、请求头或域名解析租户，查租户目录校验状态与套餐，再给出 isolated/shared 两种拓扑下的隔离分域键。挂在中间件链的 TenantContext 槽位。目录有同步与异步两份：宿主查关系库时用 AsyncTenantService + AsyncTenantStore，解析优先级与「存在/在服务」的判定两份共用。 |
| [HTTP 接口转工具（ToolBridge）](#gatewaytool-bridge) | 可用 | 把一个已有 HTTP 接口描述成 ToolSpec 交给 Agent：主机白名单、凭证注入、超时重试、响应裁剪四件事在这一层统一处理，最终产物与 @tool / MCP 工具形状一致。 |
| [统一响应封装](#gatewayunified-response) | 可用 | 纯 ASGI 中间件把业务返回与异常包成 `{"code","message","data","trace_id"}`；`text/event-stream` 与多分片响应原样透传，不改写一个字节。只包 `paths` 显式点名的路径。 |

---

<a id="gatewaya2a"></a>

### A2A 智能体间协议（服务端）

- 标识：`gateway.a2a`
- 状态：**可用**

**是什么。** 让别的智能体来调你——`AgentCard` 声明能力（skills / 输入输出模态 / 是否支持流式），`message/send` 建任务，`tasks/get` 查状态，`tasks/cancel` 取消。任务走六态状态机（submitted / working / input-required / completed / failed / canceled），`input-required` 用来向调用方要补充信息。三个方法都是标准 JSON-RPC 2.0，复用与 MCP 同一份信封实现。

**解决什么。** 多智能体协作里最容易腐烂的是**跨进程的契约**：谁负责取消、任务状态到底几个、失败了算不算终态。如果每个项目自己拍一套，「这个 agent 能不能被中断」这种问题就要读对方的代码才知道。A2A 把这些定成协议：终态不可再改（调用方据此停止轮询）、取消终态必须报错（不能让它误以为结果不会再有了）、参数错误与对象不存在用不同的错误码（一个改代码、一个换 id）。有了状态机在前，`input-required` 才不是「随便挂起」，而是「必须带一条提问消息」的可恢复中断。

**不做什么。** 不做客户端（谁去连、怎么鉴权、怎么重试是宿主的事，SDK 做客户端等于替宿主选型）；不做 `message/stream`（流式任务要与事件网关的背压语义对齐，单独一批做才有意义）；不做 Push Notification（需要出站 HTTP + 签名 + 重试，与 connector 的出站熔断高度重叠）；不做 agent card 的发现与注册（那是平台侧服务）；不与审批 `durability` 联动——`ApprovalPolicy` 目前没有这个字段，假装接上就是编造一个不存在的保证，本批只保证状态与消息经 `TaskStore` 可恢复；不在协议核心再存一份 `tenant_id`（租户边界由宿主在传输层用 `Principal` 做）。

#### SDK 用法

```python
import asyncio

from apexpilot.gateway.a2a import (
    A2AServer,
    AgentCard,
    AgentSkill,
    Artifact,
    Task,
    TaskState,
    TextPart,
    advance,
)


async def my_agent_run(text: str) -> str:
    return f"收到：{text}"


class MyExecutor:
    """宿主实现：怎么跑一个任务。

    用 advance() 推进状态，别自己构造 Task——否则状态机校验会被绕过。
    """

    async def execute(self, task: Task) -> Task:
        answer = await my_agent_run(task.history[-1].text)
        return advance(
            task,
            TaskState.COMPLETED,
            artifacts=(Artifact(name="answer", parts=(TextPart(text=answer),)),),
        )


card = AgentCard(
    name="my-agent",
    description="把发布顺序讲一遍",
    version="0.1.0",
    url="https://example.com/a2a/rpc",
    skills=(AgentSkill(id="explain", name="解释发布流程"),),
    # 如实声明：本批没有流式与推送，调用方据此决定用轮询
    capabilities={"streaming": False, "pushNotifications": False},
)

# 默认是内存 TaskStore：**重启即空**，而 A2A 客户端可能隔很久才来 tasks/get。
# 生产换持久版（协议与内存版完全一致，换掉不动业务代码）：
#   from apexpilot.adapters.sqlite import SqliteTaskStore
#   server = A2AServer(card=card, executor=MyExecutor(), store=SqliteTaskStore("a2a.db"))
server = A2AServer(card=card, executor=MyExecutor())

task = asyncio.run(
    server.handle(
        "message/send",
        {
            "message": {
                "role": "user",
                "parts": [{"kind": "text", "text": "讲讲发布顺序"}],
                "messageId": "m-1",
            }
        },
    )
)
print(task["status"]["state"])                 # completed
print(task["artifacts"][0]["parts"][0]["text"])  # 收到：讲讲发布顺序

# 标准 JSON-RPC 入口：吃一段文本、吐一段文本，传输层只管搬字节
raw = '{"jsonrpc":"2.0","id":1,"method":"tasks/get","params":{"id":"%s"}}' % task["id"]
print(asyncio.run(server.handle_rpc(raw)))

# 对象不存在用业务错误码 -32001，不是参数错 -32602：
# 前者该换 id 重试，后者该改代码——混用会让调用方选错方向
miss = '{"jsonrpc":"2.0","id":2,"method":"tasks/get","params":{"id":"nope"}}'
print(asyncio.run(server.handle_rpc(miss)))     # error.code == -32001
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# ① 能力声明（纯声明，能缓存）
curl -s localhost:8000/a2a/card -H "authorization: Bearer $TOKEN"
# => {"name":"apexpilot-demo","skills":[{"id":"explain",...}],
#     "capabilities":{"streaming":false,"pushNotifications":false},...}

# ② 完整链路：先要补充输入，再补一句后完成（同一个 taskId）
curl -s -X POST localhost:8000/a2a/demo -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"scenario":"interactive"}'
# => steps[0].state = "input-required"，且 status.message.role = "agent"
#    steps[1].state = "completed"，产出 artifacts[0]（模型真的回了话）

# ③ 对已完成的任务取消：必须被拒绝（否则调用方会以为结果不会再有了）
curl -s -X POST localhost:8000/a2a/demo -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"scenario":"cancel-terminal"}'
# => steps[1].code = -32002，error 里写着「取消没有意义」

# ④ 标准 JSON-RPC：请求体原样交给协议核心
curl -s -X POST localhost:8000/a2a/rpc -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tasks/get","params":{"id":"nope"}}'
# => {"jsonrpc":"2.0","id":1,"error":{"code":-32001,"message":"任务 nope 不存在…"}}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `scenario` | `enum(complete\|interactive\|cancel\|cancel-terminal)` | 是 | complete 短任务直接完成 / interactive 先要补充输入再完成 / cancel 取消进行中的任务 / cancel-terminal 取消已终态的任务（必须被拒绝）<br>例：`"complete"` |
| `text` | `string` | 否 | 发给智能体的一句话。demo 的 executor 会真的调一次模型（用回显代替推理）<br>例：`"把发布顺序讲一遍"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `steps` | `array<object>` | 否 | 按调用排列的轨迹。每步带 call、state；有 task 时带完整任务快照（status / history / artifacts），被拒绝的步骤带 error 与 code |
| `state` | `string` | 否 | 该步结束时任务的状态。input-required 说明在等调用方补充信息 |
| `artifacts` | `array<object>` | 否 | 任务产出。与 message 分开：artifact 是「结果」，message 是「对话」 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_400` | scenario 不在四个取值内 / text 为空 | 把 scenario 改成 whatever 后点运行 |
| `HTTP_403` | 没有 chat scope | 换成不带 chat scope 的 token 后点运行 |
| `-32001` | 任务不存在（业务错误码，不是参数错 -32602） | 对 /a2a/rpc 发一个 id 不存在的 tasks/get |
| `-32002` | 任务已在终态，取消没有意义 | scenario 选 cancel-terminal |

相关：`gateway.middleware-chain`、`gateway.idempotency`

<a id="gatewayidempotency"></a>

### 幂等（同键只执行一次）

- 标识：`gateway.idempotency`
- 状态：**可用**

**是什么。** 带 `Idempotency-Key` 头的写请求（POST/PUT/PATCH）在进程内只执行一次：首个请求执行并缓存结果，后续同键请求直接重放，响应头标 `x-idempotent-replay: true`。并发同键的后来者等首个结果；等不到回 409 而不是再执行一遍。

**解决什么。** 三个必须写清的判断。①**只认显式 `Idempotency-Key`，不拿 body 哈希兜底**：body 哈希要先读完整个请求体，读完就得替下游重放 receive，重放实现只要偏一点，下游看到的就是半个 body，故障现场极难还原。②**键里带凭证指纹**：ADR-008 把幂等排在 Identity 之前，拿不到 subject；但只用 (method, path, key) 会让两个用户撞同一个键、拿到对方的响应，所以条目里存授权头摘要，不一致就不重放——既不越权，也不违反层序。③**5xx 不缓存**：那是可重试失败，缓存它等于把一次瞬时故障固化成永久结论。流式响应同样不缓存（缓存 SSE 等于把它攒成一次性响应）。

**不做什么。** 不做跨进程幂等（进程内表，多副本部署要宿主换 Redis 等共享存储）；不缓存流式响应；不为 GET 等无副作用方法建表；不保证重放响应逐字节相同（body 里的 trace_id 属于当前请求，是真重放由 x-idempotent-replay 标记）。

#### SDK 用法

```python
from apexpilot.adapters.http import IdempotencyMiddleware, MiddlewareChain

app = MiddlewareChain(base, [IdempotencyMiddleware(ttl=300.0, max_entries=1024)])

# 客户端侧：重试时带同一个键
#   POST /orders          Idempotency-Key: fix-1   -> 201 {"serial":1}
#   POST /orders (重试)   Idempotency-Key: fix-1   -> 201 {"serial":1}
#                                                  + x-idempotent-replay: true
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# 第一次：真的执行
curl -s -D- -X POST localhost:8000/mw/idempotent \
  -H "authorization: Bearer $TOKEN" -H 'idempotency-key: fix-1'
# => 201  {"code":0,"message":"ok","data":{"serial":1,"executed":true},"trace_id":"d5b2..."}

# 第二次（同键）：重放，serial 不变，带 x-idempotent-replay
curl -s -D- -X POST localhost:8000/mw/idempotent \
  -H "authorization: Bearer $TOKEN" -H 'idempotency-key: fix-1'
# => 201  x-idempotent-replay: true
#    {"code":0,...,"data":{"serial":1,"executed":true},"trace_id":"c6da..."}

# 并发同键（真并发下也只执行一次，实测两个响应 serial 都是 1）
(curl -s -X POST localhost:8000/mw/idempotent -H "authorization: Bearer $TOKEN" \
   -H 'idempotency-key: race-1' & \
 curl -s -X POST localhost:8000/mw/idempotent -H "authorization: Bearer $TOKEN" \
   -H 'idempotency-key: race-1' & wait)
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `key` | `string` | 否 | 幂等键。面板默认每次生成一个新的；填同一个值连点两次就能看到重放<br>例：`"demo-fixed-key"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `data.serial` | `integer` | 否 | demo 侧的全局序号。**重放时不变**——它就是"只执行一次"的证据 |
| `data.executed` | `boolean` | 否 | 业务侧真的跑过了。重放时为 true（缓存的就是这次执行的结果） |
| `x-idempotent-replay` | `string` | 否 | 响应头。true 表示本次是重放，业务没再跑 |
| `code` | `number\|string` | 否 | 统一响应体的状态码（0 成功 / 字符串错误码） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `idempotency_in_flight` | 同键的首个请求还在执行，等不到结果（HTTP 409） | 同键并发且首个超过 wait_timeout；客户端用同键重试即可取回结果 |
| `HTTP_401` | 未携带凭证 | 清掉登录态后运行 |
| `跨身份复用同键` | 不会重放对方结果，按新请求执行（并记一条 warning 日志） | 两个不同 authorization 用同一个 Idempotency-Key |

相关：`gateway.middleware-chain`、`gateway.unified-response`

<a id="gatewaymiddleware-chain"></a>

### 中间件链（10 层固定序）

- 标识：`gateway.middleware-chain`
- 状态：**可用**

**是什么。** 十条槽位按 ADR-008 固定顺序装配：Trace / SubdomainPreview（留槽）/ CORS / Idempotency / Identity / TenantContext / QuotaMeter / RateLimit / Audit / UnifiedResponse。没装的槽位直接跳过，装了的层顺序不可能被传入顺序改掉。

**解决什么。** 顺序错了**不会报错**，只会让结果悄悄变样——限流排到认证前面就拿不到 subject、只能按 IP 限（刷新 token 即绕过）；统一响应排到最内就包不住外层的 401/429。这类问题在联调时表现为"有的接口对、有的接口不对"，比缺功能难查一个量级。所以本项把「层序」与「执行序」分开表达并各有测试：LAYER_ORDER 是文档里的逻辑顺序，execution_order 把 UnifiedResponse 提到最前——语义最内、实现最外，两者关系只在一处表达。

**不做什么。** 不实现 SubdomainPreview（旧系统的子域名预览特性，留槽由宿主注入，SDK 不猜业务）；不做跨进程幂等（进程内表，多副本换 Redis 是宿主的事）；不在中间件里做业务判定（权限规则、配额口径都由 kernel 给）。

#### SDK 用法

```python
from apexpilot.adapters.http import build_default_chain, create_asgi_app

base = create_asgi_app(router=router, auth=gateway, public_paths={"/healthz"})
app = build_default_chain(
    base,
    auth=gateway,                      # 装 Identity 层
    public_paths={"/healthz"},         # Identity 放行的路径
    cors_origins=("http://localhost:5174",),
    unified_paths={"/mw/unified"},     # 只对显式点名的路径改响应体
)

print([layer.value for layer in app.layers()])   # 逻辑序
# ['trace_context', 'cors', 'idempotency', 'identity',
#  'tenant_context', 'audit', 'unified_response']
print([layer.value for layer in app.order()])    # 执行序（统一响应在最前）
# ['unified_response', 'trace_context', 'cors', 'idempotency', ...]

# 装配期就会拒的三种错：同一层装两次、整不出名字的层、
# Identity 与 RateLimit 共用同一个 RateLimiter（一个请求扣两次额度）
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s localhost:8000/mw/chain -H "authorization: Bearer $TOKEN"
# => {"declared":["trace_context","subdomain_preview","cors","idempotency",
#                 "identity","tenant_context","quota_meter","rate_limit",
#                 "audit","unified_response"],
#     "layers":["trace_context","idempotency","audit","unified_response"],
#     "order":["unified_response","trace_context","idempotency","audit"]}

# declared 是架构声明的 10 层（永不随装配变化），layers 是本宿主真装了的，
# order 是实际执行顺序。三者一起看才分得清「没装」和「装错序」。
```

#### 输入

无输入参数。

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `declared` | `array` | 否 | 架构声明的 10 层（逻辑序），不随装配变化 |
| `layers` | `array` | 否 | 本宿主实际装配的层，按逻辑序 |
| `order` | `array` | 否 | 实际执行顺序。UnifiedResponse 恒在最前（语义最内 = 实现最外） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `layering_conflict` | 同一层装两次 / 认不出的层 / Identity 与 RateLimit 共用限流器 | 装配期抛 ValueError，不会拖到运行期才发现 |
| `HTTP_401` | 未携带凭证（Identity 层拦下，且该响应本身也被统一响应包装） | 清掉登录态后运行 |

相关：`gateway.unified-response`、`gateway.idempotency`

<a id="gatewayopenapi"></a>

### OpenAPI 生成与漂移检测

- 标识：`gateway.openapi`
- 状态：**可用**

**是什么。** 从路由注册表与真实 ASGI 路由生成 OpenAPI 文档，逐项比对声明与实现，报告新增 / 缺失 / 冲突的操作，并把每次变更记成 ChangeEntry。

**解决什么。** 手写文档一定会和路由脱节，而脱节的文档比没有更糟——集成方按它排期，联调最后一天才发现路径不存在。生成不碰运行时热路径，只读注册表；漂移检测给出的是「哪条声明对不上哪条路由」，不是一句「版本不一致」。

**不做什么。** 不做 Swagger UI 托管与在线调试台；不做客户端代码生成；不替宿主决定哪些路由要对外暴露（由 manifest 白名单控制）。

#### SDK 用法

```python
from apexpilot.gateway.openapi import OpenAPIRegistry, OperationSpec

reg = OpenAPIRegistry()
spec = OperationSpec(method="GET", path="/health", summary="健康检查")
print(type(reg).__name__, spec.method, spec.path, spec.summary)
```

#### HTTP 用法

```bash
# 没有独立 HTTP 端点：文档由宿主在启动时挂到 /openapi.json 等路径。
# 验证方式见 tester.commands；行为由 sdk/tests/test_openapi.py 钉住。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `method` | `string` | 是 | HTTP 方法<br>例：`"GET"` |
| `path` | `string` | 是 | 路由路径<br>例：`"/health"` |
| `secured` | `boolean` | 否 | 该操作是否需要凭证，默认 true<br>例：`true` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `document` | `object` | 否 | 由注册表生成的 OpenAPI 文档 |
| `changes` | `array<ChangeEntry>` | 否 | 声明与真实路由的差异清单 |
| `deprecated` | `array<string>` | 否 | 标记废弃但仍存在的操作 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `OpenAPIConflictError` | 同一 method + path 被重复声明且内容不同 | 跑 tests/test_openapi.py 的冲突用例 |
| `OpenAPINotFoundError` | 声明里查不到指定 operation | 跑同一测试文件里的未声明路由用例 |

相关：`gateway.middleware-chain`、`gateway.unified-response`

<a id="gatewayratelimit"></a>

### 限流接入层（分路由令牌桶）

- 标识：`gateway.ratelimit`
- 状态：**可用**

**是什么。** 可替换桶存储的令牌桶限流器，按路由与方法配规则、按主体分桶，返回放行与否、剩余额度与重试等待时间。挂在十层中间件链的 RateLimit 槽位上。存储与判定各有同步与异步两份：宿主用 redis.asyncio 这类异步客户端时走 AsyncBucketStore + AsyncRateLimitService，规则选择与键计算两份共用同一实现。

**解决什么。** 限流最容易被「做出来了但没生效」骗过去：键取 token 而不是 sub，刷新一次凭证就换一个桶；规则按路由配了，请求却走了另一条没配的路径。把键口径与分路由规则写进实现，比在业务函数里各写一份 if 更可靠。这一层没有独立 HTTP 端点，行为由单测钉住。

**不做什么。** 不做分布式限流算法（多副本共享额度由宿主实现 BucketStore / AsyncBucketStore，接 Redis 等共享存储）；不做限流后台配置界面；不在 SDK 里决定默认阈值。注意多副本共用存储时宿主必须把时钟换成 time.time——各机器的单调时钟起点不同。

#### SDK 用法

```python
from apexpilot.gateway.ratelimit import (
    AsyncRateLimitService, MemoryBucketStore, RateLimiter, RateRule,
)

# 装配：接一个 BucketStore / AsyncBucketStore（可替换成 Redis 实现），
# RateRule 按路由声明额度与 cost。限流键取主体 sub，不取 token。
# 同步入口与异步入口共用规则选择与键口径，结果一致。
print(
    RateLimiter.__name__, RateRule.__name__, MemoryBucketStore.__name__,
    AsyncRateLimitService.__name__,
)
```

#### HTTP 用法

```bash
# 没有独立 HTTP 端点：这一层由宿主挂在中间件链的 RateLimit 槽位。
# 验证方式见 tester.commands；真实行为由 sdk/tests/test_ratelimit_layer.py 钉住。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `principal_key` | `string` | 是 | 限流键，必须取主体 sub；取 token 会在刷新凭证后换桶<br>例：`"alice"` |
| `route` | `string` | 是 | 命中的路由规则名<br>例：`"chat"` |
| `method` | `string` | 否 | HTTP 方法。规则可声明 methods 只在指定方法生效（同一路径的高频只读轮询豁免、写操作不豁免）；留空时按方法限定的规则不命中<br>例：`"GET"` |
| `cost` | `number` | 否 | 本次消耗，默认 1.0<br>例：`1` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `allowed` | `boolean` | 否 | 是否放行 |
| `remaining` | `number` | 否 | 桶内剩余额度 |
| `retry_after` | `number \| null` | 否 | 被拒时建议等待的秒数 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `RATE_LIMITED` | 桶已空，返回拒绝而不是抛异常 | 跑 tests/test_ratelimit_layer.py 里的超额用例；生产里只是 allowed=false + retry_after |
| `KEY_MISMATCH` | 键取了 token 而不是 sub，刷新凭证后额度被绕过 | 把 subject 换成 token 字符串再跑同一组用例，观察两次是否被算成两个主体 |

相关：`gateway.middleware-chain`、`auth.dev-token`

<a id="gatewaytenant"></a>

### 多租户接入层（解析 / 目录 / 隔离前缀）

- 标识：`gateway.tenant`
- 状态：**可用**

**是什么。** 从凭证、请求头或域名解析租户，查租户目录校验状态与套餐，再给出 isolated/shared 两种拓扑下的隔离分域键。挂在中间件链的 TenantContext 槽位。目录有同步与异步两份：宿主查关系库时用 `AsyncTenantService` + `AsyncTenantStore`，解析优先级（凭证 > 请求头 > 域名 > 默认）与「存在/在服务」的判定两份共用同一实现，不会给出两种答案。

**解决什么。** 租户越权几乎都出在「解析完了但没校验」：头里写了个不存在的租户、已停用的租户、或域名与凭证里的租户不一致，任一放行就是跨客户数据。这里把「解析」和「目录校验」做成两步，缺归属字段时拒绝而不是猜一个默认值。

**不做什么。** 不做租户管理后台与计费套餐定义；不做跨租户数据迁移；不替宿主决定用 isolated 还是 shared 拓扑（它只影响分域键取 app_id 还是 tenant_id）。

#### SDK 用法

```python
from apexpilot.gateway.tenant import (
    AsyncMemoryTenantStore, AsyncTenantService, MemoryTenantStore,
    Tenant, TenantResolver, TenantTopology,
)

store = MemoryTenantStore([Tenant(tenant_id="acme", name="Acme")])
resolver = TenantResolver()
print(resolver.__class__.__name__, store.__class__.__name__, TenantTopology.ISOLATED.value)

# 宿主查库用异步版：store 换成按主键 SELECT 的实现即可
# await AsyncTenantService(store=AsyncMemoryTenantStore([...])).try_resolve(headers=...)
```

#### HTTP 用法

```bash
# 没有独立 HTTP 端点：由宿主挂在中间件链的 TenantContext 槽位。
# 验证方式见 tester.commands；行为由 sdk/tests/test_tenant_layer.py、test_tenant_async.py 钉住。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `header` | `string` | 否 | 取租户 id 的请求头名，默认 x-tenant-id<br>例：`"x-tenant-id"` |
| `allow_header` | `boolean` | 否 | 是否允许从头解析；关掉后只认凭证里的租户<br>例：`true` |
| `trust_host` | `boolean` | 否 | 是否允许从子域名解析租户<br>例：`false` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `tenant` | `object` | 否 | 解析并经目录校验后的租户，含状态与套餐 |
| `topology` | `enum(isolated\|shared)` | 否 | 隔离拓扑，决定分域键取 app_id 还是 tenant_id |
| `tenant_key` | `string` | 否 | 用于键前缀 / 存储分域的键 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `TenantRequiredError` | 请求里没有任何租户线索 | 跑 tests/test_tenant_layer.py 的缺租户用例 |
| `TenantMismatchError` | 凭证里的租户与头 / 域名解析出来的不一致 | 跑同一测试文件里的 mismatch 用例；生产里应拒绝而不是以头为准 |
| `TenantSuspendedError` | 租户在目录里是停用状态 | 构造 status 非 active 的 Tenant 再解析 |

相关：`policy.tenant`、`gateway.middleware-chain`

<a id="gatewaytool-bridge"></a>

### HTTP 接口转工具（ToolBridge）

- 标识：`gateway.tool-bridge`
- 状态：**可用**

**是什么。** 把一个已有 HTTP 接口描述成 ToolSpec 交给 Agent：主机白名单、凭证注入、超时重试、响应裁剪四件事在这一层统一处理，最终产物与 @tool / MCP 工具形状一致。

**解决什么。** 手写「发个请求的函数」每次都会漏这四件里的至少一件：白名单漏了会被模型诱导去打内网任意地址，凭证塞进 URL 或 body 会进日志，响应不裁剪会把整个HTML 塞进上下文。统一成 ToolSpec 之后，Agent 不关心工具来自哪里，但协议错误仍然分得清。

**不做什么。** 不做通用 HTTP 客户端与连接池管理；不做响应体的 JSON Schema 自动推断；不替宿主决定哪些内网域名可访问（白名单是宿主配置）。

#### SDK 用法

```python
from apexpilot.gateway.tool_bridge import HttpToolSpec, StaticCredentials, ToolBridge

spec = HttpToolSpec(
    tool_id="deploy.latest_release", method="GET",
    url="https://deploy.internal/api/services/{service}/releases/latest",
    parameters={"service": {"type": "string"}},
    required=("service",),
)
bridge = ToolBridge(credentials=StaticCredentials(headers={"authorization": "Bearer ..."}))
print(spec.tool_id, type(bridge).__name__)
```

#### HTTP 用法

```bash
# 没有独立 HTTP 端点：它是装配期把接口登记成工具，运行时由 Agent 调用。
# 验证方式见 tester.commands；行为由 sdk/tests/test_tool_bridge.py 钉住。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `tool_id` | `string` | 是 | 带命名空间的标识（如 deploy.latest_release），用点分隔；不含冒号<br>例：`"deploy.latest_release"` |
| `url` | `string` | 是 | 目标 URL，可含 {占位符}；主机必须在白名单内<br>例：`"https://deploy.internal/api/services/{service}/releases/latest"` |
| `response_path` | `string` | 否 | 只取响应里的这部分，避免把整页塞进上下文<br>例：`"release.version"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `tool_spec` | `object` | 否 | 交给 Agent 的 ToolSpec（含 inputSchema） |
| `call_record` | `object` | 否 | 本次调用的耗时、状态码与裁剪后结果 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `BridgePolicyError` | 目标主机不在白名单，或方法不被允许 | 跑 tests/test_tool_bridge.py 的白名单用例 |
| `BridgeTimeoutError` | 超时且重试耗尽 | 跑同一测试文件里的超时用例 |
| `BridgeCredentialError` | 缺凭证或凭证注入位置不合法 | 不传 credentials 直接调用受保护接口 |

相关：`agentkit.tool-schema`、`mcp.client`

<a id="gatewayunified-response"></a>

### 统一响应封装

- 标识：`gateway.unified-response`
- 状态：**可用**

**是什么。** 纯 ASGI 中间件把业务返回与异常包成 `{"code","message","data","trace_id"}`；`text/event-stream` 与多分片响应原样透传，不改写一个字节。只包 `paths` 显式点名的路径。

**解决什么。** 前端与集成方只认一种响应结构与一套错误码。用 BaseHTTPMiddleware 会把流式响应攒齐再发，导致 SSE 全废——旧系统 21 处 StreamingResponse 就是被这么废掉的。另一个同样重要的取舍：**包装 send 的动作必须发生在最外层**。写在 app 隔壁（语义上的"最内"）时，外层中间件自己发出的 401/429 不经过它，"包住全部异常"当场落空，症状是"有的错误是统一体、有的不是"。

**不做什么。** 不改造 text/event-stream 与多分片响应（必须透传，违反等于废掉流式）；不处理非 http scope（websocket 直接放行）；不做全局默认开启（统一响应是对外契约，改它等于改所有客户端的解析代码，宿主该按路径逐个接管）；包装失败降级为透传，中间件不能自己变成单点故障。

#### SDK 用法

```python
from apexpilot.adapters.http import UnifiedResponseMiddleware, MiddlewareChain

# 只包 /mw/unified 与 /mw/idempotent：存量端点全部保持原形状
app = MiddlewareChain(
    base,
    [UnifiedResponseMiddleware(paths={"/mw/unified", "/mw/idempotent"})],
)

# 业务侧什么都不用改：它照旧返回 Response.json({...})，
# 包成统一体是中间件的事。手写两份迟早不一致。
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s localhost:8000/mw/unified -H "authorization: Bearer $TOKEN"
# => {"code":0,"message":"ok",
#     "data":{"endpoint":"mw/unified","subject":"alice","note":"业务返回的原样内容在 data 里"},
#     "trace_id":"ff0e775feadb40818d104a67af40dfd5"}

# 没被点名的端点保持原形状（对照）：
curl -s localhost:8000/usage -H "authorization: Bearer $TOKEN"
# => {"totals":{"calls":5,...},"by_route":[...]}   ← 顶层没有被包

# 错误也成统一体（认证失败在 Identity 层发出，同样被包住）：
curl -s -o /dev/null -w '%{http_code}\n' localhost:8000/mw/unified
# 401
curl -s localhost:8000/mw/unified
# => {"code":"missing_credential","message":"请求未携带凭证","data":null,"trace_id":"..."}

# 流式端点不受影响（SSE 必须逐帧到达）：
curl -sN -X POST localhost:8000/model/stream/sse \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"message":"你好","delay_ms":120}'
# 实测首帧 0ms、第二帧 +121ms、第三帧 +242ms、done +364ms —— 没有被攒齐
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `path` | `string` | 否 | 要验证的路径。demo 里只有 /mw/unified 与 /mw/idempotent 被接管<br>例：`"/mw/unified"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `code` | `number\|string` | 否 | 成功为 0，失败为字符串错误码（如 missing_credential） |
| `message` | `string` | 否 | 给人看的说明；成功固定 "ok" |
| `data` | `object` | 否 | 业务原本的返回。失败时为 null |
| `trace_id` | `string` | 否 | 当前请求的 trace id；客户端带了合法 x-trace-id 就沿用 |
| `x-trace-id` | `string` | 否 | 响应头里的 trace id，与 body 中一致（便于在代理日志里 grep） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `missing_credential` | 未携带凭证。401 响应本身也是统一体 | 清掉登录态后访问 /mw/unified |
| `UNIFIED_RESPONSE_BUFFERED` | 流式响应被缓冲（用 BaseHTTPMiddleware 实现时的典型症状） | 用 curl -N 观察 SSE 是否逐帧到达；G-MW 门禁会直接挂 |
| `trace_id 注入` | 回显客户端 trace id 前必须过滤字符集与长度 | 把 x-trace-id 设成 "abcd\r\nX-Evil: 1"，服务端会丢弃并重新生成 |

相关：`gateway.middleware-chain`、`gateway.idempotency`
