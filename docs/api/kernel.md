<!-- 本文件由 sdk/workbench/scripts/gen-docs.mjs 从 sdk/workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# kernel

共 12 项：可用 12。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [应用工厂与生命周期](#kernelapp-factory) | 可用 | create_app(Settings) 构建一个 app 实例，startup/shutdown 管理生命周期；不启动端口、不连库、不读环境变量。 |
| [审计事件契约](#kernelaudit) | 可用 | AuditEvent + AuditSink 协议 + 十个必发触发点（REQUIRED_ACTIONS）。SDK 只出契约与触发点，落库表、保留期、查询接口全部由宿主实现；写入失败只累加 dropped，不影响业务。 |
| [会话账本（消息只追加 + 游标翻页）](#kernelchat) | 可用 | ChatStore / AsyncChatStore 两个协议：建会话、查会话、列会话、追加消息、按 after_seq 翻页。 消息只追加不修改——没有 update_message / delete_message，历史是证据。 InMemoryChatStore / AsyncInMemoryChatStore 是零依赖参考实现（异步版包装同步版， 校验与序号分配只写一份）。  |
| [多实例隔离](#kernelinstance-isolation) | 可用 | 同进程内两个 app 的事件总线、工具注册表、策略、任务队列、模型缓存、模块清单各自独立，互不可见。 |
| [计量与账单口径（Meter）](#kernelmetering) | 可用 | 记录每次模型 / 工具调用的 UsageEvent，按主体与路由聚合出输入、输出 token、调用次数、失败数与耗时，并支持 Quota 上限判定。写入失败只累加 dropped，不拖垮业务链路。 |
| [指标聚合与埋点钩子](#kernelmetrics) | 可用 | 进程内 counter / gauge / timer 聚合器，11 个标准指标名，通过 set_metrics_hook(observer) 把样本交给宿主；未设钩子时热路径只判一次 None，不建字典、不取时钟。 |
| [可观测底座（日志 / trace / 指标钩子）](#kernelobservability) | 可用 | 零第三方依赖的日志过滤器、TraceContext / Tracer / SpanExporter 协议，以及 11 个标准指标名与 set_metrics_hook 埋点钩子；app_id 与 trace_id 自动注入每条日志。 |
| [细粒度权限（RBAC / ABAC）](#kernelrbac) | 可用 | 角色（capability 集合 + 单链继承）与 ABAC 策略（资源归属 / 租户 / 环境 / 额外 scope）两层判定，结果三态（allow / deny / abstain），默认 fail-closed。 |
| [定时调度器（Cron / Interval / At）](#kernelscheduler) | 可用 | 三档时间表达式（间隔带抖动、一次性时间点、标准五字段 Cron）加上 Scheduler / Job / Schedule；任务按名字引用处理器而不是存函数对象，进程重启能把库里的任务装回来，并支持错过时间点的 MisfirePolicy。Cron 另外提供 matches(moment) 直接回答「这一刻是否命中」，与 next_after 同一口径。周字段 0-7，7 与 0 都是周日。 |
| [SQLite 持久化适配器（会话 / 任务）](#kernelsqlite) | 可用 | 用 SQLite 落地会话、消息与任务的存储实现，按 seq 游标分页拉历史、按 scope 隔离；实现的是 kernel/storage.py 定义的协议，不反过来定义协议。 |
| [策略判定](#policycheck) | 可用 | 用三条内置规则（拒匿名 → 需 scope → 租户归属）判定一次操作，返回放行与否、命中的规则，以及拒绝理由。 |
| [租户分域键](#policytenant) | 可用 | 取当前请求的分域键——isolated 拓扑返回 app_id，shared 拓扑返回主体的 tenant_id。 |

---

<a id="kernelapp-factory"></a>

### 应用工厂与生命周期

- 标识：`kernel.app-factory`
- 状态：**可用**

**是什么。** create_app(Settings) 构建一个 app 实例，startup/shutdown 管理生命周期；不启动端口、不连库、不读环境变量。

**解决什么。** 让「同一个进程里跑多个 app」成为构造上的事实而不是约定——每次调用都新建全部容器。

**不做什么。** 不做依赖注入容器（参数直接传），不管理进程级资源（端口、日志 handler、信号由宿主负责）。

#### SDK 用法

```python
# 顶层包只导出 __version__（import 零副作用 + 分层入口），内核入口在 apexpilot.kernel
from apexpilot.kernel import create_app, Settings

app = create_app(Settings(app_name="demo", env="test"))
app.startup()
try:
    ...  # 使用 app.ctx 下的容器
finally:
    app.shutdown()
```

#### HTTP 用法

```bash
# 嵌入式形态没有 HTTP 接口；网关形态由 gateway 提供，
# 尚未实现，届时本段会补上启动命令与健康检查地址。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `app_name` | `string` | 否 | 新建应用的名字；留空用 demo-factory。非法配置（空 app_name）由内置演示触发<br>例：`"demo-factory"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `app` | `App` | 否 | 持有 AppContext 与可选 router 的实例 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `SETTINGS_INVALID` | 配置非法（空 app_name、prod 下 debug=true 等） | 传入 Settings(app_name="") 并 startup |

相关：`kernel.instance-isolation`

<a id="kernelaudit"></a>

### 审计事件契约

- 标识：`kernel.audit`
- 状态：**可用**

**是什么。** AuditEvent + AuditSink 协议 + 十个必发触发点（REQUIRED_ACTIONS）。SDK 只出契约与触发点，落库表、保留期、查询接口全部由宿主实现；写入失败只累加 dropped，不影响业务。

**解决什么。** 审计是合规链条，字段一改读者的查询就全废，所以字段必须由 SDK 定死；但表结构必须跟宿主的库走（SDK 不拥有数据）。敏感键要「直接丢弃」而不是打码——打码后的 token 前六位仍然不该出现在审计里。

**不做什么。** 不做落库实现、不做保留期与合规导出（SDK 不拥有数据）、不做审计查询 UI；不记录消息正文与模型输出，只记 id 与摘要。

#### SDK 用法

```python
from apexpilot.kernel import Actor, AuditTrail, LoggingAuditSink, ResourceRef

trail = AuditTrail(LoggingAuditSink())      # 落库请实现自己的 AuditSink
trail.emit(
    "authz.denied",                          # 十个必发触发点见 REQUIRED_ACTIONS
    actor=Actor("user-1", "tenant-a"),
    resource=ResourceRef("tool", "builtin.echo"),
    outcome="deny",
    reason_code="insufficient_capability",
)
```

#### HTTP 用法

```bash
# GET  /audit/state  → {required[], dropped, recent[]}
# POST /audit/emit   → {"action": "authz.denied", "outcome": "deny"}
curl -s -X POST http://127.0.0.1:8000/audit/emit -d '{"action":"authz.denied"}'
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `action` | `string` | 否 | 稳定英文码；只接受 REQUIRED_ACTIONS 里的十项，或 audit.custom.* 前缀<br>例：`"authz.denied"` |
| `outcome` | `string` | 否 | allow / deny / error<br>例：`"deny"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `event` | `AuditEvent` | 否 | 已落契约的事件（敏感键已丢弃，*_id 引用保留） |
| `dropped` | `number` | 否 | sink 抛异常丢掉的事件数 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `AUDIT_ACTION_UNKNOWN` | 未知审计 action（只允许内置十项或 audit.custom.* 前缀） | action="whatever.happened" |
| `AUDIT_OUTCOME_INVALID` | outcome 必须是 allow/deny/error | outcome="maybe" |

相关：`kernel.metrics`

<a id="kernelchat"></a>

### 会话账本（消息只追加 + 游标翻页）

- 标识：`kernel.chat`
- 状态：**可用**

**是什么。** ChatStore / AsyncChatStore 两个协议：建会话、查会话、列会话、追加消息、按 after_seq 翻页。 消息只追加不修改——没有 update_message / delete_message，历史是证据。 InMemoryChatStore / AsyncInMemoryChatStore 是零依赖参考实现（异步版包装同步版， 校验与序号分配只写一份）。


**解决什么。** 会话历史最容易被各写一份：同一套表上出现两种读法时，字段一漂移就会有「同一条消息在两处 顺序不同」。把归属（tenant + owner 两段）、序号、翻页游标定成协议后，换存储实现不改变行为。 序号是必须的：同一毫秒的多条消息靠时间戳排不出先后，而游标必须是稳定的整数。


**不做什么。** 不做标题生成、不做消息内容的业务校验（只校验角色）、不做跨会话搜索；不改不删消息。


#### SDK 用法

```python
import asyncio
from apexpilot.kernel import AsyncChatStore, AsyncInMemoryChatStore, ChatScope

async def main() -> None:
    store: AsyncChatStore = AsyncInMemoryChatStore()
    scope = ChatScope(tenant_id="t1", owner_id="u1")

    conv = await store.create(scope, title="demo")
    await store.append(scope, conv.id, role="user", text="你好", payload={"content": "你好"})
    page = await store.page(scope, conv.id, after_seq=0)
    print(conv.seq, [m.seq for m in page])

asyncio.run(main())
```

#### HTTP 用法

```bash
# 嵌入式形态没有 HTTP 接口；对外会话接口见 gateway / modules.chat。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `scope` | `ChatScope` | 是 | 归属，tenant_id 与 owner_id 两段都要（只有一段就会串读或跨租户串号）<br>例：`"ChatScope(tenant_id=\"t1\", owner_id=\"u1\")"` |
| `title` | `string` | 否 | 会话标题，列表页展示用<br>例：`"demo"` |
| `role` | `string` | 是 | 消息角色，取值见 MESSAGE_ROLES（user / assistant / system / tool）<br>例：`"user"` |
| `payload` | `object` | 是 | 完整消息体（通常是 Message.to_dict()）；role / text 只是它的冗余投影<br>例：`"{\"content\": \"你好\"}"` |
| `after_seq` | `integer` | 否 | 翻页游标，取上一页最后一条的 seq；0 表示从头<br>例：`"0"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `Conversation` | `object` | 否 | id / scope / created_at / title / seq（seq 是当前最大消息序号，0 表示还没有消息） |
| `ChatMessage` | `object` | 否 | seq / role / text / payload / created_at |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `CHAT_INVALID` | 参数非法（limit 越界、未知角色、payload 不是对象、显式 id 撞已有会话） | store.append(scope, cid, role="robot", text="x", payload={}) |
| `CONVERSATION_NOT_FOUND` | 会话不存在或不属于该 scope | 用另一个 owner 的 scope 去 append / page |

相关：`kernel.sqlite`

<a id="kernelinstance-isolation"></a>

### 多实例隔离

- 标识：`kernel.instance-isolation`
- 状态：**可用**

**是什么。** 同进程内两个 app 的事件总线、工具注册表、策略、任务队列、模型缓存、模块清单各自独立，互不可见。

**解决什么。** 插件生态要求「一个宿主进程里装多个应用」时，任何共享可变状态都会让 A 的改动泄漏到 B，且极难复现。

**不做什么。** 不隔离进程级资源（端口、根 logger、事件循环）——那是宿主的；也不做跨进程隔离。

#### SDK 用法

```python
# 顶层包只导出 __version__（import 零副作用 + 分层入口），内核入口在 apexpilot.kernel
from apexpilot.kernel import create_app, Settings

a = create_app(Settings(app_name="a", env="test"))
b = create_app(Settings(app_name="b", env="test"))
a.ctx.tool_registry.register("module:x.echo", lambda: "A")

assert not b.ctx.tool_registry.has("module:x.echo")   # 互不可见
```

#### HTTP 用法

```bash
# 无 HTTP 接口。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `app_count` | `integer` | 否 | 同时创建的实例数<br>例：`2` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `isolated` | `boolean` | 否 | 六项容器是否全部互不可见 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `APP_STATE_ERROR` | 已 shutdown 的 app 再次 startup | 先 shutdown() 再 startup() |

相关：`kernel.app-factory`

<a id="kernelmetering"></a>

### 计量与账单口径（Meter）

- 标识：`kernel.metering`
- 状态：**可用**

**是什么。** 记录每次模型 / 工具调用的 UsageEvent，按主体与路由聚合出输入、输出 token、调用次数、失败数与耗时，并支持 Quota 上限判定。写入失败只累加 dropped，不拖垮业务链路。

**解决什么。** 配额靠猜，限流就会变成「谁先来谁占满」；而计量放内存，重启清零、多副本各算一份，额度看起来永远用不完。把「这次能不能调」和「这一次花了多少」放在同一份数据上，账单和限流才不会互相打架。

**不做什么。** 不做账单出账与发票；不做跨副本账本同步（由宿主接共享 Recorder）；不替宿主定价。

#### SDK 用法

```python
from apexpilot.kernel.metering import Meter, UsageEvent

meter = Meter()
event = UsageEvent(kind="llm", name="smart", input_tokens=12, output_tokens=8, ok=True)
print(type(meter).__name__, event.kind, event.name, event.input_tokens + event.output_tokens)
```

#### HTTP 用法

```bash
# 没有独立 HTTP 端点：计量由网关在调用结算时写入，宿主自行暴露查询接口。
# 试验台里 /usage 与 /model/quota 是它的两个视图；行为由 sdk/tests/test_metering.py 钉住。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `kind` | `string` | 是 | 事件类别，如 llm / tool<br>例：`"llm"` |
| `name` | `string` | 是 | 被计量的路由或工具名<br>例：`"smart"` |
| `input_tokens / output_tokens` | `integer` | 否 | 本次用量，缺省为 0<br>例：`12` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `usage_total` | `object` | 否 | 按主体 / 路由聚合的用量与耗时 |
| `dropped` | `integer` | 否 | 写入失败被丢弃的事件数，只因出错增长 |
| `quota` | `object` | 否 | 当前额度与剩余量 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `QuotaExceededError` | 用量超过 Quota 上限，拒绝本次调用 | 跑 tests/test_metering.py 的超额用例 |
| `MeteringError` | 账本写入或聚合非法 | 跑同一测试文件里的非法事件用例；业务侧只累加 dropped，不抛给调用方 |

相关：`model.quota`、`auth.usage`

<a id="kernelmetrics"></a>

### 指标聚合与埋点钩子

- 标识：`kernel.metrics`
- 状态：**可用**

**是什么。** 进程内 counter / gauge / timer 聚合器，11 个标准指标名，通过 set_metrics_hook(observer) 把样本交给宿主；未设钩子时热路径只判一次 None，不建字典、不取时钟。

**解决什么。** 观测数据要在「SDK 侧统一命名」和「宿主侧选 exporter」之间切开。两边都做一遍，最终会得到两套名字对不上的指标——出了问题连不上同一条时间线。而默认开着的聚合器会拖慢嵌入式形态，所以未设钩子必须是零开销。

**不做什么。** 不做 exporter（Prometheus / OTel / statsd 一律留在宿主）；不做指标存储、查询接口、告警阈值；不做后台 flush 线程（一进程多实例时会重复上报）。

#### SDK 用法

```python
from apexpilot.kernel import MetricsRegistry
from apexpilot.kernel.metrics import API_LATENCY, LLM_TOKENS

metrics = MetricsRegistry()
metrics.set_hook(lambda sample: print(sample.as_dict()))   # 你的 exporter 写在这里

metrics.counter(LLM_TOKENS, 128, route="smart", kind="in")
metrics.observe(LLM_LATENCY, 812.5, model="gpt-4o")   # 已经算好毫秒数时用这个
with metrics.timer(API_LATENCY, route="/chat", status="200"):
    ...
```

#### HTTP 用法

```bash
# GET  /metrics/state   → {enabled, dropped, standard[], samples[]}
# POST /metrics/hook    → {"enabled": true|false}
# POST /metrics/record  → {"name": "llm_tokens", "value": 1}
curl -s -X POST http://127.0.0.1:8000/metrics/hook -d '{"enabled":true}'
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `enabled` | `boolean` | 否 | 是否挂上钩子。关掉之后 record 仍然成功，但样本不再增长（这就是零开销的验证方式）<br>例：`"true"` |
| `name` | `string` | 否 | 指标名，取自 METRIC_NAMES<br>例：`"llm_tokens"` |
| `value` | `number` | 否 | 本次累加值<br>例：`"128"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `samples` | `MetricSample[]` | 否 | 当前聚合值（未设钩子时恒为空数组） |
| `dropped` | `number` | 否 | 钩子抛异常丢掉的样本数 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `SAMPLE_RATE_INVALID` | sample_rate 必须在 (0, 1] 区间 | MetricsRegistry(sample_rate=0) |
| `MAX_LABEL_VALUES_INVALID` | max_label_values 必须 >= 1 | MetricsRegistry(max_label_values=0) |

相关：`kernel.audit`

<a id="kernelobservability"></a>

### 可观测底座（日志 / trace / 指标钩子）

- 标识：`kernel.observability`
- 状态：**可用**

**是什么。** 零第三方依赖的日志过滤器、TraceContext / Tracer / SpanExporter 协议，以及 11 个标准指标名与 set_metrics_hook 埋点钩子；app_id 与 trace_id 自动注入每条日志。

**解决什么。** 一个进程里跑多个 app 实例时，日志混在一起等于没日志——分不清哪条属于谁。把 app_id / trace_id 做成过滤器的固有字段，比在每个业务函数里手拼前缀可靠。指标钩子未设置时热路径只判一次 None，不建字典、不取时钟，观测不能反过来拖慢业务。

**不做什么。** 不做 Prometheus / OTLP exporter 实现（由宿主接自己的 exporter）；不做日志落库与检索；不改标准库 logging 的全局配置。

#### SDK 用法

```python
import logging
from apexpilot.kernel.logging import AppLogFilter, AppLogFormatter, get_logger
from apexpilot.kernel.trace import Tracer, TraceContext
from apexpilot.kernel.metrics import METRIC_NAMES, MetricsRegistry

tracer = Tracer("demo")
print(type(tracer).__name__, TraceContext.__name__, len(METRIC_NAMES), AppLogFilter.__name__)
```

#### HTTP 用法

```bash
# 没有独立 HTTP 端点：日志与 trace 由宿主接 exporter，指标由 set_metrics_hook 交给宿主。
# 试验台里 /metrics/state 与 /audit/state 是两个视图；行为由 sdk/tests/test_trace.py 等钉住。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `app_id` | `string` | 是 | 实例标识，注入每条日志与 span<br>例：`"demo"` |
| `observer` | `callable` | 否 | set_metrics_hook 的观察者；不设时热路径只判一次 None<br>例：`"my_prometheus_hook"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `logger` | `logging.Logger` | 否 | 带 app_id / trace_id 过滤器的 logger |
| `span` | `object` | 否 | 一次操作的 trace 段，含 trace_id 与耗时 |
| `samples` | `array<MetricSample>` | 否 | 交给 observer 的指标样本 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `NO_HOOK` | 未设 metrics hook，样本不落任何地方但热路径不额外开销 | 不调 set_metrics_hook 直接跑业务，观察 MetricsRegistry 不建字典、不取时钟 |
| `TRACE_MISSING` | 日志缺 trace_id 时无法串联同一次请求 | 跑 tests/test_trace.py 的无上下文用例；生产里应由中间件链最外层注入 |

相关：`kernel.metrics`、`kernel.audit`

<a id="kernelrbac"></a>

### 细粒度权限（RBAC / ABAC）

- 标识：`kernel.rbac`
- 状态：**可用**

**是什么。** 角色（capability 集合 + 单链继承）与 ABAC 策略（资源归属 / 租户 / 环境 / 额外 scope）两层判定，结果三态（allow / deny / abstain），默认 fail-closed。

**解决什么。** scope 只能表达「一类操作」，表达不了「这条记录归谁」。没有细粒度层时，要么把权限塞进 scope 字符串（组合爆炸且改一次要重新发 token），要么在每个模块里各写一遍 if 判断（漏一处就是越权）。统一到一层后，越权只可能发生在这一处。

**不做什么。** 不做通用策略 DSL（能算表达式就得有人维护解释器，而九成条件是「自己的资源」或「某租户」）；不做跨租户角色共享；不做管理 UI/API（宿主自建）；不替代 gateway/auth 的 scope 准入，两者是「与」关系。

#### SDK 用法

```python
from apexpilot.kernel import (
    Action,
    MemoryPolicyStore,
    MemoryRoleStore,
    Principal,
    RbacPolicy,
    RbacEngine,
    Role,
)

roles = MemoryRoleStore()
roles.add_role(Role("viewer", frozenset({"doc:read"})))
roles.add_role(Role("editor", frozenset({"doc:write"}), inherits="viewer"))  # 单链继承
roles.assign("alice", "acme", "editor")

policies = MemoryPolicyStore()
# 与角色是"与"关系：这条 deny 连 admin 都按住
policies.add(RbacPolicy("no-delete", effect="deny", capability="doc:delete"))
# 白名单语义：doc:write 只在自己是 owner 时成立
policies.add(RbacPolicy("own-docs", capability="doc:write", owner_only=True))

rbac = RbacEngine(roles, policies)
principal = Principal(subject_id="alice", tenant_id="acme", scopes=frozenset({"chat"}))

# 继承生效：editor 自动带上 viewer 的 doc:read
print(rbac.check(principal, Action("doc", "read")).effect)          # Effect.ALLOW
# 自己的文档可以写
print(rbac.check(principal, Action("doc", "write", {"owner": "alice"})).allowed)  # True
# 别人的文档被策略挡住，理由码能区分是"没能力"还是"策略不许"
other = rbac.check(principal, Action("doc", "write", {"owner": "bob"}))
print(other.reason_code)                                            # policy_denied

# 拒绝即抛：HTTP 层据此出 403（策略源挂了出 503，两者不混）
rbac.require(principal, Action("doc", "delete"))
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# 1) 角色表 + 当前主体实际拿到的 capability（继承链已展开）
curl -s localhost:8000/rbac/state -H "authorization: Bearer $TOKEN"
# => {"tenant":"demo","subject":"alice","subject_roles":["viewer"],
#     "subject_capabilities":["doc:read","knowledge:read"],
#     "roles":[{"name":"viewer","capabilities":["doc:read","knowledge:read"],"inherits":null},
#              {"name":"editor","capabilities":["doc:write"],"inherits":"viewer"}, ...],
#     "assignments":[{"tenant":"demo","subject":"alice","roles":["viewer"]}, ...],
#     "policies":[{"name":"no-delete-in-demo","effect":"deny","capability":"doc:delete"}, ...]}

# 2) 有权限：allow，策略层 abstain（没有策略涉及 doc:read）
curl -s -X POST localhost:8000/rbac/check -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"resource":"doc","verb":"read"}'
# => {"capability":"doc:read","effect":"allow","policy_effect":"abstain","reason_code":"ok",...}

# 3) 没权限：deny，理由里只有 capability（资源 id 不会出现在 403 里）
curl -s -X POST localhost:8000/rbac/check -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"resource":"doc","verb":"write"}'
# => {"capability":"doc:write","effect":"deny","reason_code":"insufficient_capability",
#     "reason":"doc:write","roles":["viewer"],"matched":[]}

# 4) 自我提权被拒（没有 user:* 就改不了分配）
curl -s -X POST localhost:8000/rbac/assign -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"subject":"alice","roles":["admin"]}'
# => 403 {"error":{"code":"insufficient_capability","message":"无权修改角色分配：..."}}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `resource` | `string` | 否 | 资源类型（capability 的前半段）<br>例：`"doc"` |
| `verb` | `string` | 否 | 动作（capability 的后半段）<br>例：`"read"` |
| `owner` | `string` | 否 | 资源归属者；配合 owner_only 策略演示「只能改自己的」<br>例：`"alice"` |
| `env` | `string` | 否 | 环境条件；配合 context_equals 策略<br>例：`"prod"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `capability` | `string` | 否 | 归一后的 `resource:verb` |
| `effect` | `string` | 否 | 最终结论 allow / deny / abstain |
| `policy_effect` | `string` | 否 | 策略层的结论；与 effect 分开，用来区分「角色没过」和「策略没过」 |
| `reason_code` | `string` | 否 | ok / insufficient_capability / policy_denied / policy_unavailable |
| `reason` | `string` | 否 | 拒绝理由；insufficient_capability 时只有 capability，不含资源 id |
| `subject_capabilities` | `array<string>` | 否 | 展开继承链后的实际能力并集 |
| `matched` | `array<string>` | 否 | 命中的策略名（排查时直接定位到是哪条策略） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `insufficient_capability` | 缺少 capability | 用 viewer 角色去写文档 |
| `policy_denied` | 策略明确拒绝，或白名单未命中 | 用 admin 去删文档（no-delete-in-demo 挡住） |
| `policy_unavailable` | 角色源 / 策略源不可用（fail-closed） | 自定义 RoleStore 抛异常时 |

相关：`kernel.metrics`、`kernel.audit`、`auth.whoami`

<a id="kernelscheduler"></a>

### 定时调度器（Cron / Interval / At）

- 标识：`kernel.scheduler`
- 状态：**可用**

**是什么。** 三档时间表达式（间隔带抖动、一次性时间点、标准五字段 Cron）加上 Scheduler / Job / Schedule；任务按名字引用处理器而不是存函数对象，进程重启能把库里的任务装回来，并支持错过时间点的 MisfirePolicy。Cron 另外提供 matches(moment) 直接回答「这一刻是否命中」，与 next_after 同一口径。周字段 0-7，7 与 0 都是周日。

**解决什么。** 把巡检写成 `while True: sleep(300)` 有三个具体问题：重启就断、多副本重复跑、错过了没法补。表达式写错也不该等第一次触发才暴露——Cron 在构造时就校验字段数与范围。注意 `Cron("0 0 1 * 1")` 是「每月 1 号**或**每周一」，POSIX 就是取或，别自作聪明改成且。

**不做什么。** 不做分布式选主与跨副本去重（由宿主接共享存储）；不做 cron 表达式的可视化编辑器；不替宿主决定错过后补跑几次。

#### SDK 用法

```python
from datetime import datetime, timezone
from apexpilot.kernel.scheduler import At, Cron, CronError, Interval, Scheduler

nightly = Cron("0 3 * * *")
every = Interval(300, jitter=10)
once = At(datetime(2026, 12, 7, 3, 0, tzinfo=timezone.utc))
print(type(nightly).__name__, type(every).__name__, type(once).__name__, Scheduler.__name__)
```

#### HTTP 用法

```bash
# 没有独立 HTTP 端点：调度器由宿主在 startup 时注册处理器与任务、重启时装回。
# 验证方式见 tester.commands；行为由 sdk/tests/test_scheduler.py 与 test_schedule_module.py 钉住。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `expr` | `string` | 是 | 标准五字段 cron 表达式（分 时 日 月 周）；四字段会直接报 CronError。周 0-7，7 与 0 都是周日<br>例：`"0 3 * * *"` |
| `seconds` | `number` | 否 | Interval 的间隔秒数<br>例：`300` |
| `jitter` | `number` | 否 | 抖动秒数，多副本时避免同一秒一起打下游<br>例：`10` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `next_run` | `datetime` | 否 | 下次触发时间 |
| `job` | `object` | 否 | 含处理器名、schedule 与 misfire 策略的任务记录 |
| `run_record` | `object` | 否 | 本次执行结果，用于判断错过后要不要补 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `CronError` | 字段数不是 5，或分钟 / 小时 / 日 / 月 / 周（0-7）超出范围 | 跑 tests/test_scheduler.py 的非法表达式用例，例如 Cron("0 3 * *") |
| `DuplicateJobError` | 同名任务重复注册 | 跑同一测试文件里的重复注册用例；重启装回时不能重复跑 |

相关：`event.publish`、`modules.chat`

<a id="kernelsqlite"></a>

### SQLite 持久化适配器（会话 / 任务）

- 标识：`kernel.sqlite`
- 状态：**可用**

**是什么。** 用 SQLite 落地会话、消息与任务的存储实现，按 seq 游标分页拉历史、按 scope 隔离；实现的是 kernel/storage.py 定义的协议，不反过来定义协议。

**解决什么。** 会话与任务在进程内放着，重启就没了，出问题时连「当时跑到哪一步」都查不到。给一个零依赖、开箱可用的落盘实现，宿主可以先跑起来，等需要多副本再换成自己的存储后端——换的是适配器，不是业务代码。

**不做什么。** 不做数据库迁移框架与 schema 版本管理；不做多副本同步与连接池；不把 SQLite 当成唯一存储（同协议还有内存 / SQL / Redis 实现）。

#### SDK 用法

```python
from apexpilot.adapters.sqlite import SqliteChatStore, SqliteTaskStore

chats = SqliteChatStore(":memory:")
tasks = SqliteTaskStore(":memory:")
print(type(chats).__name__, type(tasks).__name__)
```

#### HTTP 用法

```bash
# 没有独立 HTTP 端点：存储由宿主在 create_app 时注入，业务只认协议。
# 验证方式见 tester.commands；行为由 sdk/tests/test_sqlite_store.py 钉住。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `path` | `string` | 是 | 数据库文件路径；:memory: 用于测试<br>例：`":memory:"` |
| `conversation_id` | `string` | 否 | 按会话取消息时的 id<br>例：`"conv-1"` |
| `seq` | `integer` | 否 | 分页游标，从该序号之后取<br>例：`0` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `conversation` | `object` | 否 | 会话记录（含归属与创建时间） |
| `messages` | `array<object>` | 否 | 按 seq 升序的消息，含完整消息体可回灌模型 |
| `task` | `object` | 否 | 任务记录（input / output / error / duration_ms） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `ConversationNotFoundError` | 指定会话不存在 | 跑 tests/test_sqlite_store.py 的未存在会话用例 |
| `ChatInvalidError` | 消息体或角色非法 | 跑同一测试文件里的非法消息用例；写入前拦掉，不落半条脏数据 |

相关：`modules.chat`、`session.pool`

<a id="policycheck"></a>

### 策略判定

- 标识：`policy.check`
- 状态：**可用**

**是什么。** 用三条内置规则（拒匿名 → 需 scope → 租户归属）判定一次操作，返回放行与否、命中的规则，以及拒绝理由。

**解决什么。** 「有引擎没规则」等于没有权限——PolicyEngine 早就在，但装配的人得自己从零写，写错的地方没人能发现。这一组规则的共同点是拒得有理由：缺哪个 scope、资源属于谁、主体属于谁，都写在返回里。最关键的一条是租户归属：调用方没在 context 里声明资源归属时，规则是拒绝而不是放行——「忘了填」和「确认它属于我」在数据上无法区分，fail-closed 是唯一安全的方向。面板上把 resource_tenant 从 acme 改成 globex 或干脆留空，三种结果都能看到。

**不做什么。** 不做规则 DSL（表达式求值 + 错误定位 + 无 IDE 补全，换来的只是「不用重启改策略」，而那个需求的真解是配置中心）；不做 RBAC/ABAC 框架（要角色继承、策略树、审计报表的应该接 Casbin/OPA）；不改 PolicyEngine 的 fail-closed 语义（无规则=拒绝是对的，只补一个 AllowAll 让「确认不限」可以表达）。

#### SDK 用法

```python
from apexpilot.kernel import Action, PolicyEngine, Principal
from apexpilot.kernel.policy_rules import DenyAnonymous, RequireScope, TenantMatch

engine = PolicyEngine("shop")
for rule in (DenyAnonymous(), RequireScope("order:read"), TenantMatch()):
    engine.add_rule(rule)

alice = Principal("alice", tenant_id="acme", scopes=frozenset({"order:read"}))
print(engine.evaluate(alice, Action("order", "read", {"resource_tenant": "acme"})).allowed)
# True
print(engine.evaluate(alice, Action("order", "read", {"resource_tenant": "globex"})).allowed)
# False
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","tenant":"acme","scopes":["admin"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/policy/check -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"resource":"order","verb":"read","resource_tenant":"acme"}'
# => {"allowed":true,"policy":"deny_anonymous、require_scope、tenant_match",...}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `resource` | `string` | 是 | 被请求的资源，如 order / admin<br>例：`"order"` |
| `verb` | `string` | 是 | 动作，如 read / write<br>例：`"read"` |
| `resource_tenant` | `string` | 否 | 资源归属租户。留空就演示「缺归属字段被拒」——规则不猜，缺就拒<br>例：`"acme"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `allowed` | `boolean` | 否 | 是否放行 |
| `policy` | `string` | 否 | 命中的规则名（多条用顿号连接） |
| `reason` | `string` | 否 | 拒绝理由。含缺的 scope、资源租户与主体租户 |
| `principal` | `object` | 否 | 当前身份：subject / tenant / scopes / anonymous |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_401` | 未携带凭证 | 清掉登录态后运行 |

相关：`policy.tenant`、`auth.whoami`

<a id="policytenant"></a>

### 租户分域键

- 标识：`policy.tenant`
- 状态：**可用**

**是什么。** 取当前请求的分域键——isolated 拓扑返回 app_id，shared 拓扑返回主体的 tenant_id。

**解决什么。** 这是 Q-12 两种租户拓扑的收敛点。业务代码不该写 `if isolation == "shared"`：那个分支会出现在几十个地方，而漏写一处就是串数据（用户 A 看到用户 B 的记忆）。收敛成 ctx.tenant_key(principal) 之后，「漏写」不可能发生——你没得选。另一个刻意的行为：shared 下主体没有租户时直接抛 AppStateError，不返回空串。空串会变成一张所有租户共享的表，那是这种设计能造成的最坏结果。

**不做什么。** 不做租户切换中间件（从请求里解析租户是宿主的事——token 里有什么、header 里有什么，SDK 不知道）；不做自动 SQL 注入（Q-12 明确不承诺，裸 SQL 千变万化，静态注入做不好就是假安全）；不在 app 级上下文上挂 tenant 属性（租户是请求级的，挂个恒定值只会在 shared 下给出错误答案）。

#### SDK 用法

```python
from apexpilot.kernel import AppContext, Settings

# isolated（默认）：一租户一实例
ctx = AppContext(app_id="app-1", settings=Settings(app_name="x"))
print(ctx.tenant_key())          # 'app-1'

# shared：一实例多租户
shared = AppContext(
    app_id="app-2",
    settings=Settings(app_name="y", isolation="shared", tenant_isolation="app_managed"),
)
print(shared.tenant_key(principal))   # 'acme'
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","tenant":"acme","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s localhost:8000/policy/tenant -H "authorization: Bearer $TOKEN"
# demo 默认 isolated => {"isolation":"isolated","tenant_key":"apexpilot-demo"}
# 用 APEX_DEMO_ISOLATION=shared 重启后 => {"isolation":"shared","tenant_key":"acme"}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `token` | `string` | 否 | 留空用试验台登录态<br>例：`"（留空，用登录态）"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `isolation` | `string` | 否 | 当前 app 的租户拓扑：isolated / shared |
| `tenant_key` | `string` | 否 | 分域键。shared 下主体无租户时为 null（错误在 error 字段） |
| `subject` | `string` | 否 | 当前主体 id |
| `error` | `string` | 否 | shared 下主体无租户时的报错。**不会退回空串** |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_401` | 未携带凭证 | 清掉登录态后运行 |

相关：`policy.check`、`memory.recall`
