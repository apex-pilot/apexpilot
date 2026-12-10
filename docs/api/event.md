<!-- 本文件由 sdk/workbench/scripts/gen-docs.mjs 从 sdk/workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# event

共 4 项：可用 4。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [事件发布](#eventpublish) | 可用 | 往事件总线发一条事件，返回它在网关里的全局 `offset` 与 `replay` 能力。发布走的是**同一条**经过白名单校验、租户注入与统计的路，而不是绕过网关直接写总线。 |
| [网关统计](#eventstats) | 可用 | 读事件网关的累计计数：订阅者数、已投递、观测类丢弃、领域类断开、白名单拒绝，以及 `replay` 是否可用。 |
| [事件订阅（真 SSE）](#eventsubscribe) | 可用 | 把事件总线上的事件以 `text/event-stream` **边发生边推**。每帧带 `id:`（事件的全局 offset），客户端把它当 `Last-Event-ID` 回传即可从断开处接着读；不配存储时如实降级（响应头 `x-event-replay=none`，帧里没有 `id:`）。 |
| [事件 WebSocket 推送](#eventws) | 可用 | 事件订阅的第二条传输：WS 连接上用首帧（或 query）声明 topics 与 resume_from，服务端先补课再实时推送，帧里的 seq 与 SSE 的 id 完全一致。 |

---

<a id="eventpublish"></a>

### 事件发布

- 标识：`event.publish`
- 状态：**可用**

**是什么。** 往事件总线发一条事件，返回它在网关里的全局 `offset` 与 `replay` 能力。发布走的是**同一条**经过白名单校验、租户注入与统计的路，而不是绕过网关直接写总线。

**解决什么。** 面板要能演示订阅，总得有人造数。但造数如果直接调 `bus.publish`，那面板上看到的「事件从哪来」就是一条只存在于演示里的路径，与业务代码里真正发生的事不是同一个入口——接受的东西越多，越容易在什么也不验证的情况下得到「看起来正常」。另外租户必须由**令牌**决定而不是请求体说了算：否则任何人都能给别家租户发事件，事件层的隔离就只剩句空话。

**不做什么。** 不做批量发布（一次多条会让「哪条失败」的语义变复杂，而它服务不了任何真实场景）；不做事件去重（同一条事件发两次是合法的业务语义，是否重复取决于消费端怎么处理，网关不该替它决定）；不做投递确认（发布成功 = 入总线，不是 = 被某个人收到）。

#### SDK 用法

```python
from apexpilot.gateway.event import EventGateway

events = EventGateway(bus, allowed_topics=("domain.", "telemetry."))

# 业务代码发事件：不受网关白名单限制的那条路（直接 bus.publish）依然可用，
# 只是它不经过租户注入与计数——对外入口一律走网关
bus.publish("domain.order.created", {"tenant": "acme", "id": "o-1"})

# 想统一切到网关的收口（白名单 + 计数）
event = events.publish("domain.order.created", {"id": "o-1"})
print(event.offset)        # 配了 store 就是全局递增序号；没配就是 0
print(events.replay_available)   # 能不能续推
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' \
  -d '{"sub":"alice","tenant":"acme","scopes":["event:subscribe","event:publish"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/events/publish -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"topic":"domain.order.created","payload":{"id":"o-1"}}'
# => {"type":"domain.order.created","event_id":"78a1...","offset":1,"replay":"offset"}

# 白名单外的 topic 会被 400：这是**故意的**，不是漏配
curl -s -X POST localhost:8000/events/publish -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"topic":"internal.tool","payload":{}}'
# => {"error":{"code":"bad_request","message":"事件主题 'internal.tool' 不允许对外订阅..."}}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `topic` | `string` | 是 | 事件主题。必须在网关白名单内（demo 只放 `domain.` 与 `telemetry.`）<br>例：`"domain.order.created"` |
| `payload` | `string` | 否 | JSON 对象（不是字符串、不是数组）。写了租户的令牌会被自动注入 `tenant`<br>例：`"{\"id\":\"o-1\"}"` |
| `kind` | `enum(telemetry\|domain)` | 否 | 显式声明投递类别。不填就沿用主题前缀规则（`telemetry./metric./trace./log.` → 最多一次，其余 → 至少一次）。**填了就以它为准**，两套规则不投票<br>例：`"telemetry"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `type` | `string` | 否 | 实际落到总线上的事件类型 |
| `event_id` | `string` | 否 | 事件 id（排查时把它当搜索关键字） |
| `kind` | `string` | 否 | 这条事件实际声明的投递类别；`null` 表示没声明、按主题前缀判定 |
| `offset` | `integer` | 否 | 全局递增序号；没配存储时为 0 |
| `replay` | `string` | 否 | offset（能续推）/ none（没配存储，只能收新事件） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_400` | topic 不在白名单内 / payload 不是合法 JSON 对象 / topic 为空 | 把 topic 填成 internal.tool 后运行 |
| `HTTP_403` | 令牌缺少 event:publish | 用只带 event:subscribe 的票点运行（面板上先补 scopes） |
| `HTTP_401` | 未携带凭证 | 清掉试验台登录态后运行 |

相关：`event.subscribe`、`event.stats`

<a id="eventstats"></a>

### 网关统计

- 标识：`event.stats`
- 状态：**可用**

**是什么。** 读事件网关的累计计数：订阅者数、已投递、观测类丢弃、领域类断开、白名单拒绝，以及 `replay` 是否可用。

**解决什么。** 「有没有人在听」与「谁掉队了」只能靠计数看。两种配置错都会先出现在这里：`delivered` 一直涨而 `subscribers` 是 0，说明**有人在推、没人在听**（渲染端断了但业务还在干活）；`overflowed` 涨说明订阅者消费得比产生慢——已经按「至少一次」把它断开了，它会带 `Last-Event-ID` 回来，但反复出现就说明该扩容或该降级成轮询了。只看订阅端界面是看不出这些的：那边永远只看到自己收到的几条。

**不做什么。** 不做历史趋势与导出（只给当前累计值，要曲线就接 Prometheus，那需要时间序列存储，不是事件总线的职责）；不做按订阅者维度的明细（排障时必要，但首页堆明细会让人把「个例」当「全局」）；不做告警阈值（阈值是宿主的策略）。

#### SDK 用法

```python
from apexpilot.gateway.event import EventGateway

events = EventGateway(bus, allowed_topics=("domain.", "telemetry."))

stats = events.stats()
print(stats)
# {'subscribers': 2, 'delivered': 40, 'dropped': 0, 'overflowed': 0,
#  'rejected': 1, 'replay': 'offset', 'allowed_topics': ['domain.', 'telemetry.']}

# 想把它接进自己的监控：只要拿得到这几个数字就行，SDK 不预设上报方式
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' \
  -d '{"sub":"alice","tenant":"acme","scopes":["event:subscribe","event:publish"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# 先订阅一条（另开终端），再回来看计数：subscribers 会变成 1
curl -s localhost:8000/events/stats -H "authorization: Bearer $TOKEN"
# => {"subscribers":1,"delivered":2,"dropped":0,"overflowed":0,"rejected":0,
#     "replay":"offset","allowed_topics":["domain.","telemetry."]}
```

#### 输入

无输入参数。

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `subscribers` | `integer` | 否 | 当前还活着的订阅者数（断开的不算） |
| `delivered` | `integer` | 否 | 推给订阅者的条数。**同一事件给 3 个订阅者就是 3**——不是事件的条数 |
| `dropped` | `integer` | 否 | 按「最多一次」背压丢掉的条数。判定依据见下面两个字段 |
| `dropped_by_kind` | `integer` | 否 | 上面 `dropped` 里**按事件显式声明的 kind** 判定的条数 |
| `dropped_by_topic` | `integer` | 否 | 上面 `dropped` 里**按主题前缀兜底**判定的条数。这个数一直涨，说明大家在靠命名约定而不是显式声明——改名就会静默改掉投递保证 |
| `overflowed` | `integer` | 否 | 领域类背压**断开**的订阅者数。> 0 说明有人消费得比产生慢 |
| `rejected` | `integer` | 否 | 被白名单拒掉的请求数。涨了说明有人在订/发不该订的主题 |
| `replay` | `string` | 否 | offset（能续推）/ none（没配存储） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_403` | 令牌缺少 event:subscribe | 用只带 chat 的票点运行 |
| `HTTP_401` | 未携带凭证 | 清掉试验台登录态后运行 |

相关：`event.subscribe`、`event.publish`

<a id="eventsubscribe"></a>

### 事件订阅（真 SSE）

- 标识：`event.subscribe`
- 状态：**可用**

**是什么。** 把事件总线上的事件以 `text/event-stream` **边发生边推**。每帧带 `id:`（事件的全局 offset），客户端把它当 `Last-Event-ID` 回传即可从断开处接着读；不配存储时如实降级（响应头 `x-event-replay=none`，帧里没有 `id:`）。

**解决什么。** 轮询有两个绕不开的代价：一是**延迟由轮询间隔决定**（想快点就得勤扫，扫得勤就空转）；二是**推进节奏是假的**——面板上看起来「事件陆续到达」，其实是一个批次里同时到的。真 SSE 让「什么时候到的」变成可观测的事实：首帧到末帧的间隔就是服务端的推送节奏，断了就是断了。另一个更容易被忽略的问题是**慢客户端**：如果发布方等订阅者，一个连不上网的客户端就能把整个应用拖慢，而日志里只看到「服务普遍变慢」。

**不做什么。** 不做 WebSocket（Q-13 裁决：SSE 单向推已够，而 WS 要处理双向帧、心跳与代理兼容，多出的复杂度没有对应需求）；不做跨进程广播（只留 `EventRelay` SPI，宿主接 Redis / Kafka 自己实现）；不做消息持久化（存储是宿主的 `EventStore`，网关只用它做补课）；不做 topic 通配订阅（`*` 是内部能力，对外暴露等于把工具调用、模型记账、别的租户的事件全广播出去）：`validate_topics` 先拒掉它，所以外部客户端走不到；而宿主自己的内部订阅者可以显式用 `("*",)` 收全量——宿主流里的事件名不成体系（`FILE_CHANGED` 与 `task.started` 并存），逐命名空间列举写不全，漏一个就是悄悄少推一类事件。

#### SDK 用法

```python
from apexpilot.adapters.http import Router
from apexpilot.gateway.event import EventGateway, mount_events
from apexpilot.kernel.event import EventBus

# store 是可选的：配了就支持「断开重连补课」（至少一次），
# 没配就只能推新事件（响应头会如实写 x-event-replay: none）
bus = EventBus(app_id="my-app", store=my_store)
events = EventGateway(bus, allowed_topics=("domain.", "telemetry."))

router = Router()
mount_events(router, events)          # GET /events?topics=domain.order（scope event:subscribe）

# 业务代码里发事件：发布方**不会**被订阅者拖住（这是背压设计的全部意义）
bus.publish("domain.order.created", {"tenant": "acme", "id": "o-1"})

# 背压语义按类别分开：
#   telemetry./metric./trace. 这类观测数据 → 队列满时丢最旧（丢几条无所谓）
#   domain 这类业务事件        → 队列满时**断开订阅者**（让它带 Last-Event-ID 回来补课）
# 要换规则就注入自己的判定函数：
# events = EventGateway(bus, allowed_topics=("domain.",), policy_of=my_policy)
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' \
  -d '{"sub":"alice","tenant":"acme","scopes":["event:subscribe","event:publish"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# 先造两条事件（不然订阅那头没东西可看）
curl -s -X POST localhost:8000/events/publish -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"topic":"domain.order.created","payload":{"id":"o-1"}}'
# => {"type":"domain.order.created","event_id":"...","offset":1,"replay":"offset"}

# 订阅：-N 关掉 curl 的输出缓冲，否则你看不出「一条一条到」
# 第一条是补课（历史里 offset>0 的都推给你），之后是实时的
curl -sN "localhost:8000/events?topics=domain.order" -H "authorization: Bearer $TOKEN"
# id: 1
# event: event
# data: {"type":"domain.order.created","event_id":"...","timestamp":...,"payload":{"id":"o-1"}}
#
# id: 2                                ← 另开一个终端 publish 一条就会立刻出现在这里
# ...

# 续推：带着上次收到的 id 重连，1 之前的不再重发（这就是「至少一次」的落点）
curl -sN "localhost:8000/events?topics=domain.order" -H "authorization: Bearer $TOKEN" \
  -H 'last-event-id: 1'

# 网关侧的计数：订阅者数 / 投递 / 丢弃 / 断开 / 拒绝
curl -s localhost:8000/events/stats -H "authorization: Bearer $TOKEN"
# => {"subscribers":1,"delivered":2,"dropped":0,"overflowed":0,"rejected":0,
#     "replay":"offset","allowed_topics":["domain.","telemetry."]}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `topics` | `string` | 是 | 订阅的主题前缀，逗号分隔。通配符 `*` 会被拒——对外只放白名单内的前缀<br>例：`"domain.order"` |
| `duration_ms` | `integer` | 否 | 订阅窗口（毫秒，默认 3000）。**这条流不会自己结束**，面板必须有个到点收工的上限<br>例：`3000` |
| `last_event_id` | `integer` | 否 | 从这个 offset **之后**开始读。填 0 或留空=从头（有存储时会把已有的先补给你）<br>例：`0` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `frames` | `integer` | 否 | 窗口内收到的帧数 |
| `with_id` | `integer` | 否 | 带 `id:` 的帧数。为 0 说明服务端没配存储（只能收新事件，不能续推） |
| `first_id / last_id` | `integer` | 否 | 首帧与末帧的 offset，用来验证「补课 + 续推」两段是连续的 |
| `gap_ms` | `integer` | 否 | 首末帧到达间隔。大于零说明帧是**陆续到达**的，不是攒齐了一次吐出来 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_400` | topic 不在白名单内 / Last-Event-ID 不是 >= 0 的整数 | 把 topics 填成 internal.tool 后运行 |
| `HTTP_403` | 令牌缺少 event:subscribe | 用只带 chat 的票点运行（先在「签发开发令牌」里把 scopes 补上） |
| `HTTP_401` | 未携带凭证 | 清掉试验台登录态后运行 |
| `NO_EVENT` | 订阅窗口内没有收到任何事件 | 还没造数就点运行——先用「事件发布」发一条，或把 topics 换成 telemetry. |

相关：`model.sse`、`connector.deliver`

<a id="eventws"></a>

### 先订阅后消费（接入窗口）

- 标识：`event.pre-subscribe`
- 状态：**可用**

**是什么。** `astream_events(topics=..., sub=已建好的订阅者)` 收下调用方提前 `subscribe()` 建好的订阅者；流结束时照常注销（`detach` 幂等，调用方自己再注销一次也无害）。

**解决什么。** 宿主的「接入点」与「消费点」天然不同步：连接进来那一刻要登记订阅，消费要等事件循环调度推送任务。订阅若等到流第一次迭代才发生，这个窗口里的事件已经分发过去、队列里没有——客户端永远收不到，表现是「刚连上时的第一条事件偶尔丢」，而且极难复现。把订阅提前到接入点，窗口就消失了。

**不做什么。** 不替调用方管理订阅者的生命周期（谁建谁注销）；不做「订阅前的历史补课」（那要 store，见 `x-event-replay`）；`sub` 的 topics 必须与参数一致，不一致直接报错——静默按其中一份执行会让「订阅了却没收到」变成无解之谜。

### 事件 WebSocket 推送

- 标识：`event.ws`
- 状态：**可用**

**是什么。** 事件订阅的第二条传输：WS 连接上用首帧（或 query）声明 topics 与 resume_from，服务端先补课再实时推送，帧里的 seq 与 SSE 的 id 完全一致。

**解决什么。** SSE 在部分网关/反代上会被缓冲或超时掐断，而 WS 是双向长连接，更适合高频交互场景。但两条传输必须共享同一套续推游标与背压规则——各写一套的唯一结果是「换个传输就漏读或重读」，而那种 bug 只在生产偶发。

**不做什么。** 不做「SSE 不通自动降级到 WS」（重连语义不能随网络状况变化）；不做对外 topic 通配订阅（`*` 一律拒）；不做跨进程广播（那是 EventRelay）；不提供浏览器端重连封装（退避策略属宿主）。

#### SDK 用法

```python
from apexpilot.adapters.http import WebSocketApp, WebSocketAuth, WebSocketRouter
from apexpilot.gateway.event import EventGateway, mount_events, mount_events_ws

events = EventGateway(bus, allowed_topics=("domain.", "telemetry."))

# 两种传输挂在同一个网关实例上：白名单、背压、seq 空间都只有一份
mount_events(router, events)                     # SSE:  GET /events
ws_router = WebSocketRouter()
mount_events_ws(ws_router, events)               # WS:   GET /events/ws
websocket = WebSocketAuth(WebSocketApp(ws_router), gateway)  # 浏览器 WS 不能带 Authorization 头

# 客户端：query 形式
#   wss://host/events/ws?token=<jwt>&topics=domain.order&resume_from=12
# 或首帧形式（连上后立刻发一条）：
#   {"topics": ["domain.order"], "resume_from": 12}
```

#### HTTP 用法

```bash
# WS 没有 HTTP 响应头，所以「这条流能不能补课」靠首帧 hello 告知：
#   {"type":"hello","topics":["domain.order"],"cursor":12,"replay":"offset"}
# 之后每条事件一帧，seq 与 SSE 的 id: 相等：
#   {"type":"event","seq":13,"topic":"domain.order","event_id":"...","payload":{...}}
#
# 拒绝握手（未授权 / topic 不在白名单）用 1008 policy violation，
# 客户端该去改请求，而不是重连重试。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `topics` | `string` | 是 | 逗号分隔的主题；必须在事件网关白名单内<br>例：`"domain.demo"` |
| `resume_from` | `number` | 否 | 从哪个 seq 之后开始收；不传表示从头（有 store 时会补历史）<br>例：`"2"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `hello.replay` | `string` | 否 | offset = 有 store 可续推；none = 断了接不上（与 SSE 的 x-event-replay 同口径） |
| `hello.cursor` | `number` | 否 | 服务端确认的起点 seq |
| `event.seq` | `number` | 否 | 事件序号，与 SSE 的 `id:` 完全相等 |
| `event.topic` | `string` | 否 | 事件主题（SSE 里放在 data.type，WS 单独成字段） |
| `event.payload` | `object` | 否 | 事件载荷（含租户字段时会按订阅者租户过滤） |
| `closeCode` | `number` | 否 | 1008 = 参数非法或未授权；1009 = 消息过大；1011 = 服务端内部错误 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `ws_policy_violation` | 关闭码 1008 —— 缺 scope、topic 不在白名单、首帧解析失败 | 不带 ?token= 直接连，或订阅 internal.* 主题 |
| `ws_handshake_timeout` | 连接后 5s 内没有收到首帧（且 query 里也没给 topics），关闭码 1008 | 连上却不发首帧 |

相关：`event.publish`、`event.subscribe`、`event.stats`
