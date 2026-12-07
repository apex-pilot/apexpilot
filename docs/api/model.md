<!-- 本文件由 sdk/workbench/scripts/gen-docs.mjs 从 sdk/workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# model

共 10 项：可用 8 / 灰度 2。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [模型响应缓存](#modelcache) | 可用 | 用 CachingProvider 给任意 ModelProvider 包一层缓存。默认关闭；带工具、高温、多模态的请求永不缓存；流式按原块边界回放，命中时逐块到达的节奏与真实调用一致。 |
| [模型调用（非流式）](#modelinvoke) | 可用 | 经 ModelGateway 发起一次非流式模型调用，返回文本、结束原因与 token 用量。 |
| [Agent 走模型网关](#modelprovider) | 可用 | 把「某主体 × 某路由」绑成一个 ModelProvider 形状的视图，交给 Agent(model=...)。此后 agent 的每一轮模型调用都走网关的准入（路由 → scope → 配额）与结算（账本 + 计量），调用方拿到的 usage 与账本记的是同一份。 |
| [配额状态](#modelquota) | 可用 | 查看当前主体各档配额的已用量、上限、剩余与窗口长度；窗口口径与累计口径并列显示。 |
| [韧性（重试 / 降级 / 熔断）](#modelresilience) | 可用 | 网关级的三件韧性：按可重试错误退避重试、沿显式链降级、按 provider 模型独立熔断。三件事共用一条调用链，默认全关。 |
| [运行时模型配置（接你自己的模型）](#modelruntime-config) | 可用 | 在面板上把 `kind` / `base_url` / `model` / `api_key` 下发给 demo_server，之后 `/agent/run` 就走**你的**模型，而不是 demo 的脚本 provider。三个端点——`POST /model/config` 下发、`GET` 读状态、`DELETE` 清除。配置只存进程内存，重启即回到脚本。响应里的 `provider` 是唯一权威：`scripted` 表示没接上，`real:<vendor>:<model>` 才是真接上了。 |
| [模型调用（真 SSE）](#modelsse) | 可用 | 经 ModelGateway 发起流式调用，并把 Provider 的每一片**即刻**推给客户端（`text/event-stream`）。帧类型三种：`chunk` / `done` / `error`，每帧到达时刻就是时间轴上的时刻。 |
| [模型调用（流式）](#modelstream) | 可用 | 经 ModelGateway 发起流式调用，逐片拿到增量文本；网关在流结束、调用方中断、provider 抛错三种退出路径上都结算用量。 |
| [Anthropic Messages 协议适配器](#modelanthropic) | 灰度 | 内置一份零依赖的 `ModelProvider` 实现，认的是 **Anthropic Messages 协议**（`POST /v1/messages`、`x-api-key` 头、SSE 命名事件、`tool_use` / `tool_result` content block）。 |
| [OpenAI 兼容协议适配器](#modelopenai-compat) | 灰度 | 内置一份零依赖的 `ModelProvider` 实现，认的是 **OpenAI 兼容协议**（`POST {base_url}/chat/completions`、SSE 分帧、tool_calls 按 index 分片累积、`stream_options.include_usage`）。DeepSeek / 通义 / 月之暗面 / vLLM / Ollama / one-api 对外都是这套，一份实现覆盖一片。 |

---

<a id="modelcache"></a>

### 模型响应缓存

- 标识：`model.cache`
- 状态：**可用**

**是什么。** 用 CachingProvider 给任意 ModelProvider 包一层缓存。默认关闭；带工具、高温、多模态的请求永不缓存；流式按原块边界回放，命中时逐块到达的节奏与真实调用一致。

**解决什么。** 同一份请求反复打真实模型是最常见的浪费（试验台连点、CI 重跑、文档示例）。但缓存错了比不缓存更糟——带工具的请求缓存后工具调用序列会消失，高温请求缓存后多样性没了。所以跳过条件写死在策略里，且每次跳过都记具体原因（disabled / tools / temperature / multimodal:*），命中率低时能查出来。写入失败只累加 dropped，不拖垮业务。

**不做什么。** 默认不缓存（enabled=False 是硬规则，上收能力默认关）；不缓存带工具的请求（除非显式 cache_tool_calls=True）；不缓存温度超过 temperature_max 的请求；不跨进程序列化（进程内 MemoryCacheStore）；不改变 ModelProvider 协议。

#### SDK 用法

```python
# runnable: 本片段自包含，test_docs_snippets.py 会真跑一遍
from apexpilot.agentkit import BaseModelProvider, ModelChunk
from apexpilot.agentkit.cache import CachePolicy, CachingProvider


class StubProvider(BaseModelProvider):
    @property
    def model_id(self) -> str:
        return "demo/echo"

    async def _astream(self, messages, *, tools=(), **options):
        yield ModelChunk(delta_text="固定答复", finish_reason="stop")


policy = CachePolicy(enabled=True, ttl=300.0)
cached = CachingProvider(StubProvider(), policy=policy)
print(policy.enabled, policy.ttl)  # True 300.0

# cached 仍是 ModelProvider，可直接交给 Agent(model=cached)
# stats = cached.stats.as_dict()
# print(stats["hits"], stats["skip_reasons"])  # 每次跳过都记原因
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/model/cache -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"enabled":true}'
# => {"enabled":true,"same_text":true,"hits":1,"misses":1,"skip_reasons":{}}

# 关掉缓存：两次都未命中，skip_reasons 记 disabled
curl -s -X POST localhost:8000/model/cache -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"enabled":false}'
# => {"enabled":false,"hits":0,"misses":2,"skip_reasons":{"disabled":2}}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `enabled` | `boolean` | 否 | 是否启用缓存，默认 false（上收能力默认关）<br>例：`true` |
| `ttl` | `number` | 否 | 缓存有效期（秒），默认 300，必须为正<br>例：`300` |
| `temperature_max` | `number` | 否 | 温度高于此值不缓存，默认 0.2<br>例：`0.2` |
| `cache_tool_calls` | `boolean` | 否 | 是否缓存带工具的请求，默认 false（工具调用序列会丢失）<br>例：`false` |
| `max_entries` | `integer` | 否 | 内存缓存条目上限，默认 512，至少 1<br>例：`512` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `hits` | `integer` | 否 | 命中次数 |
| `misses` | `integer` | 否 | 未命中次数 |
| `skip_reasons` | `object` | 否 | 各跳过原因的计数（disabled / tools / temperature / multimodal:* / store_error） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `ValueError` | ttl 必须为正（秒） | 构造 CachePolicy(ttl=0) |
| `ValueError` | billing 只能是 none / full | 构造 CachePolicy(billing="partial") |
| `ValueError` | max_entries 必须 >= 1 | 构造 CachePolicy(max_entries=0) |

相关：`model.invoke`、`model.stream`、`model.sse`

<a id="modelinvoke"></a>

### 模型调用（非流式）

- 标识：`model.invoke`
- 状态：**可用**

**是什么。** 经 ModelGateway 发起一次非流式模型调用，返回文本、结束原因与 token 用量。

**解决什么。** 这是模型能力的唯一入口。路由、scope、配额、记账四件事都在网关里判完，调用方只看到「调哪个名字、拿到什么」——判据只有一处，就不会出现某个模块忘了判。

**不做什么。** 不做供应商适配（那是 ModelProvider 的事）；不做自动降级（已裁决 fail closed——降级会静默降低质量，调用方无从察觉）；不做重试退避（重试属 engine，网关盲目重试会让配额翻倍消耗）。

#### SDK 用法

```python
import asyncio

from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import BaseModelProvider, ModelChunk, Usage
from apexpilot.gateway.model import ModelGateway, ModelRoute
from apexpilot.kernel.policy import Principal


class EchoProvider(BaseModelProvider):
    @property
    def model_id(self) -> str:
        return "demo/echo"

    async def _astream(self, messages, *, tools, **options):
        yield ModelChunk(
            delta_text=f"收到：{messages[-1].text}",
            usage=Usage(input_tokens=5, output_tokens=3),
            finish_reason="stop",
        )


gateway = ModelGateway([ModelRoute("smart", EchoProvider())])
principal = Principal(subject_id="alice", scopes=frozenset({"model:invoke"}))

response = asyncio.run(
    gateway.ainvoke(principal, "smart", [Message.user("你好")])
)
print(response.message.text, response.usage.total_tokens)  # 收到：你好 8
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/model/invoke \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"model":"smart","message":"你好"}'
# => {"model":"smart","text":"[demo/smart] 收到：你好","usage":{"total_tokens":20},...}

# 换成 premium：默认 token 没有 model:premium → 403
curl -s -X POST localhost:8000/model/invoke \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"model":"premium","message":"hi"}'
# => {"error":{"code":"forbidden",...}} [403]
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `model` | `string` | 否 | 路由名，不是供应商模型名。smart 无 scope 要求；premium 需要 model:premium<br>例：`"smart"` |
| `message` | `string` | 是 | 用户输入。空字符串会被拒绝（空输入要么是前端 bug，要么是误点）<br>例：`"用一句话解释什么是模型网关"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `text` | `string` | 否 | assistant 回复文本 |
| `finish_reason` | `string` | 否 | 结束原因，通常为 stop |
| `usage.input_tokens` | `integer` | 否 | 输入 token 数 |
| `usage.output_tokens` | `integer` | 否 | 输出 token 数 |
| `usage.total_tokens` | `integer` | 否 | 合计；供应商没给用量时为 0，不省略字段 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_404` | 路由名不存在，响应里会列出可用路由 | 把 model 改成 nope 后运行 |
| `HTTP_403` | 缺少该路由要求的 scope | 把 model 改成 premium（默认 token 没有 model:premium） |
| `HTTP_429` | 超出配额；窗口口径带 Retry-After，累计口径不带 | 把 demo 的 daily 限额改小后连续调用 |

相关：`model.stream`、`model.quota`

<a id="modelprovider"></a>

### Agent 走模型网关

- 标识：`model.provider`
- 状态：**可用**

**是什么。** 把「某主体 × 某路由」绑成一个 ModelProvider 形状的视图，交给 Agent(model=...)。此后 agent 的每一轮模型调用都走网关的准入（路由 → scope → 配额）与结算（账本 + 计量），调用方拿到的 usage 与账本记的是同一份。

**解决什么。** Agent 持有的 model 只有 astream(messages) 一个位置参数，而网关的准入需要「谁在调」和「调哪条路由」两个上下文。没有这层就只能让 agent 直接打裸 provider——scope、配额、记账全失效，而调用方完全看不出区别：返回的文本一模一样，只有账本不会涨。

**不做什么。** 不缓存这个视图（它持有 principal，按主体缓存等于让缓存键变成「谁在用」，而主体数没有上界）；不翻译准入异常（QuotaExceededError 不是 ModelError，翻译成模型错误会让 ReAct 当成可自愈反复重试，那正是配额被刷穿的方式）；不含任何供应商 wire 格式——那是 ModelProvider 实现方的事。

#### SDK 用法

```python
import asyncio

from apexpilot.agentkit import Agent
from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import BaseModelProvider, ModelCapabilities, ModelChunk, Usage
from apexpilot.gateway.model import (
    MemoryQuotaLedger,
    ModelGateway,
    ModelRoute,
    QuotaLimit,
    StaticQuotaPolicy,
    grant_with,
)
from apexpilot.kernel.policy import Principal


class EchoProvider(BaseModelProvider):
    @property
    def model_id(self) -> str:
        return "vendor/gpt-x"

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities(supports_streaming=True)

    async def _astream(self, messages, *, tools, **options):
        yield ModelChunk(
            delta_text=f"收到：{messages[-1].text}",
            usage=Usage(input_tokens=10, output_tokens=5),
            finish_reason="stop",
        )


ledger = MemoryQuotaLedger()
gateway = ModelGateway(
    [ModelRoute("smart", EchoProvider())],
    quota_policy=StaticQuotaPolicy(
        grant_with(QuotaLimit("daily", 10_000, window_seconds=86_400))
    ),
    ledger=ledger,
)
principal = Principal(subject_id="alice", scopes=frozenset({"model:invoke"}))


async def main() -> None:
    # 一行：principal 与路由名被绑进一个 ModelProvider
    agent = Agent(
        name="q",
        instructions="用一句话回答用户。",
        model=gateway.provider_for(principal, "smart"),
    )
    result = await agent.run([Message.user("你好")])

    print(agent.model.model_id)              # smart —— 路由名，不是 vendor/gpt-x
    print(result.usage.total_tokens)         # 15
    print([s.used for s in gateway.quota_state(principal)])   # [15]


asyncio.run(main())
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s localhost:8000/model/governed \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"model":"smart","message":"你好"}'
# => {"model":"smart","vendor_model":"demo/smart",
#     "capabilities":{"supports_tools":false,"supports_streaming":true,...},
#     "text":"[demo/smart] 收到：你好","usage":{"total_tokens":15,...},
#     "ledger":[{"name":"daily","before":0,"after":15,"delta":15}, ...]}

# 换成 premium 会 403：那条路由要求 model:premium，而 agent 不会把它吞成一次工具失败
curl -s -o /dev/null -w '%{http_code}\n' localhost:8000/model/governed \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"model":"premium","message":"你好"}'
# => 403
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `model` | `string` | 否 | 路由名（不是供应商 model_id）；改成 premium 可看到 403<br>例：`"smart"` |
| `message` | `string` | 否 | 交给 agent 的一句话；不要用空串——那会先被 400 拒掉<br>例：`"你好"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `model` | `string` | 否 | 对外报的路由名；与底层 vendor_model 故意分离 |
| `vendor_model` | `string` | 否 | 底层 provider 的 model_id，只用于对照「两者确实是两个东西」 |
| `capabilities` | `object` | 否 | 被路由 provider 的能力，原样透传；网关自己从不声明能力 |
| `text` | `string` | 否 | agent 的最终答复 |
| `usage.total_tokens` | `integer` | 否 | agent 聚合后的用量；与账本本次增量一致 |
| `ledger` | `array<QuotaDelta>` | 否 | 各档额度调用前后的差值；delta 为 0 说明这次没记账 |
| `ledger[].delta` | `integer` | 否 | 本次调用记到这一档的量；正常应等于 usage.total_tokens |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_403` | 缺少该路由要求的 scope | 把 model 改成 premium（它要求 model:premium）后运行 |
| `HTTP_404` | 路由名不存在 | 把 model 改成 nope 后运行——装配期就失败，不会空跑一轮 |
| `HTTP_400` | message 为空 | 把 message 改成空格后运行 |

相关：`model.invoke`、`model.quota`、`agentkit.agent-run`

<a id="modelquota"></a>

### 配额状态

- 标识：`model.quota`
- 状态：**可用**

**是什么。** 查看当前主体各档配额的已用量、上限、剩余与窗口长度；窗口口径与累计口径并列显示。

**解决什么。** 配额最怕「配了但不生效」。这个面板读的是网关准入时用的同一个账本，所以「这里显示已满」与「下一次调用被拒」必然是同一件事——不会出现面板说还有额度、调用却 429。

**不做什么。** 不做提额（额度由 QuotaPolicy 决定，属宿主配置）；不显示其他主体的用量（那需要管理员权限，demo 里没有）；不做历史曲线（需要时序库）。

#### SDK 用法

```python
from apexpilot.agentkit.model import BaseModelProvider, ModelChunk, Usage
from apexpilot.gateway.model import (
    MemoryQuotaLedger,
    ModelGateway,
    ModelRoute,
    QuotaLimit,
    StaticQuotaPolicy,
    grant_with,
)
from apexpilot.kernel.policy import Principal


class EchoProvider(BaseModelProvider):
    @property
    def model_id(self) -> str:
        return "demo/echo"

    async def _astream(self, messages, *, tools, **options):
        yield ModelChunk(
            delta_text="ok", usage=Usage(input_tokens=12, output_tokens=8), finish_reason="stop"
        )


# 两档同时生效：每日窗口 + 终身累计
gateway = ModelGateway(
    [ModelRoute("smart", EchoProvider())],
    quota_policy=StaticQuotaPolicy(
        grant_with(
            QuotaLimit("daily", 10_000, window_seconds=86_400),
            QuotaLimit("lifetime", 100_000),          # window_seconds=None 即累计
        )
    ),
    ledger=MemoryQuotaLedger(),
)
principal = Principal(subject_id="alice", scopes=frozenset({"model:invoke"}))

for snapshot in gateway.quota_state(principal):
    print(snapshot.name, snapshot.used, "/", snapshot.limit,
          "剩余", snapshot.remaining, "窗口", snapshot.window_seconds)
# daily 0 / 10000 剩余 10000 窗口 86400
# lifetime 0 / 100000 剩余 100000 窗口 None
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s localhost:8000/model/quota -H "authorization: Bearer $TOKEN"
# => {"subject":"alice","routes":["smart","premium"],
#     "limits":[{"name":"daily","used":40,"limit":10000,"remaining":9960,
#                "window_seconds":86400,"exhausted":false},
#               {"name":"lifetime","used":40,"limit":100000,"remaining":99960,
#                "window_seconds":null,"exhausted":false}]}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `token` | `string` | 否 | 留空用试验台登录态；配额按 token 里的 sub 分账<br>例：`"（留空，用登录态）"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `subject` | `string` | 否 | 配额归属的主体 |
| `routes` | `array<string>` | 否 | 当前可用的路由名 |
| `limits` | `array<QuotaLimitState>` | 否 | 各档限额；window_seconds 为 null 表示累计口径 |
| `limits[].exhausted` | `boolean` | 否 | 已用是否达到上限；为 true 时下一次调用会被拒 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_401` | 未携带凭证 | 清掉登录态后运行 |

相关：`model.invoke`、`model.stream`

<a id="modelresilience"></a>

### 韧性（重试 / 降级 / 熔断）

- 标识：`model.resilience`
- 状态：**可用**

**是什么。** 网关级的三件韧性：按可重试错误退避重试、沿显式链降级、按 provider 模型独立熔断。三件事共用一条调用链，默认全关。

**解决什么。** 供应商超时和 5xx 是必然而非意外，没有重试就只能把错误抛给用户；没有降级就只能等供应商恢复；没有熔断则每次请求都要先白等一次超时。更关键的是三者必须一起定语义——重试会把计量记三遍、降级会绕开配额、已出 chunk 的流式重试会让前端拼出两段不连续文本。

**不做什么。** 不做自动选模型（降级只沿显式链，否则成本与配额不可预测）；不做全局熔断（键是 provider 模型，一个模型挂不牵连其他）；不做断线续推（属事件网关）；不给没配策略的路由加任何默认重试。

#### SDK 用法

```python
from apexpilot.agentkit.model import BaseModelProvider, ModelChunk, ModelTimeoutError, Usage
from apexpilot.gateway.model import (
    BreakerPolicy,
    ModelGateway,
    ModelRoute,
    RetryPolicy,
)


class Echo(BaseModelProvider):
    def __init__(self, model_id: str, *, broken: bool = False) -> None:
        self._model_id = model_id
        self._broken = broken

    @property
    def model_id(self) -> str:
        return self._model_id

    async def _astream(self, messages, *, tools, **options):
        if self._broken:
            raise ModelTimeoutError(f"{self._model_id} 超时")
        yield ModelChunk(
            delta_text=f"[{self._model_id}] ok",
            usage=Usage(input_tokens=10, output_tokens=5),
            finish_reason="stop",
        )


gateway = ModelGateway(
    [
        ModelRoute(
            "primary",
            Echo("vendor/a", broken=True),
            retry=RetryPolicy(max_attempts=2, base_delay=0.5),      # 首发 + 2 次重试
            fallbacks=("backup",),                                  # 重试耗尽才降级
            breaker=BreakerPolicy(failure_threshold=5, open_seconds=30),
        ),
        ModelRoute("backup", Echo("vendor/b")),
    ]
)

# 主路由一直超时：重试 2 次 → 降级到 backup，最终成功
response = await gateway.ainvoke(principal, "primary", [Message.user("hi")])
print(response.message.text)   # [vendor/b] ok

# 没配策略的路由行为完全不变：一次调用、抛原始异常
gateway.route("backup").retry is None   # True
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# 1) 看配置与熔断实时状态
curl -s localhost:8000/model/resilience/state -H "authorization: Bearer $TOKEN"
# => {"routes":[{"name":"flaky","fallbacks":["smart"],
#               "retry":{"max_attempts":2,"base_delay":0.05,...},
#               "breaker":{"failure_threshold":3,"open_seconds":10,...}}, ...],
#     "breakers":{},                      # 还没失败过
#     "flaky":{"fails_left":0,"calls":0}}

# 2) 只坏 1 次 → 重试后主路由自己答，不降级
curl -s -X POST localhost:8000/model/resilience/flaky -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"fails":1}'
curl -s -X POST localhost:8000/model/resilience/try -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"route":"flaky"}'
# => {"ok":true,"text":"[demo/flaky-echo] 收到：ping","flaky":{"calls":2,...}}

# 3) 一直坏 → 重试耗尽 → 降级到 smart；3 次失败同时把熔断打开
curl -s -X POST localhost:8000/model/resilience/flaky -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"fails":99}'
curl -s -X POST localhost:8000/model/resilience/try -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"route":"flaky"}'
# => {"ok":true,"text":"[demo/smart] 收到：ping","flaky":{"calls":3,...},
#     "breakers":{"demo/flaky":{"state":"open","failures":0,"probes":0}}}

# 4) 再调一次：熔断打开，flaky 一次都不碰（calls 不变）
curl -s -X POST localhost:8000/model/resilience/try -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"route":"flaky"}'
# => {"ok":true,"text":"[demo/smart] 收到：ping","flaky":{"calls":3,...}}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `route` | `string` | 否 | 要调的路由名（留空用 flaky）<br>例：`"flaky"` |
| `fails` | `number` | 否 | 让 flaky 档接下来坏几次；0 = 立刻恢复<br>例：`"1"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `routes[]` | `array<object>` | 否 | 每条路由的 fallbacks / retry / breaker 配置；为 null 表示该策略没开 |
| `breakers` | `object` | 否 | 键为 provider 模型的熔断快照（closed / open / half_open、窗口内失败数、探测位） |
| `text` | `string` | 否 | 实际作答内容；前缀 [provider/model] 直接说明这次由主路由还是降级路由答的 |
| `code` | `string` | 否 | 失败时的稳定错误码：retry_exhausted / breaker_open / stream_interrupted / quota_exceeded |
| `flaky.calls` | `number` | 否 | flaky 档被真实调用的累计次数；两次调用之间不变即证明「熔断没有触网」 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `retry_exhausted` | 重试用尽且无降级可走 | 把 fails 设成大于重试次数，并去掉 fallbacks |
| `breaker_open` | 目标路由熔断中且没有可用降级 | 连续失败达到阈值后立刻再调，且该路由没有 fallbacks |
| `stream_interrupted` | 流式已产出 chunk 后中断，不重试 | 走 /model/stream 调 flaky 并在中途失败 |

相关：`model.invoke`、`model.quota`、`model.stream`

<a id="modelruntime-config"></a>

### 运行时模型配置（接你自己的模型）

- 标识：`model.runtime-config`
- 状态：**可用**

**是什么。** 在面板上把 `kind` / `base_url` / `model` / `api_key` 下发给 demo_server，之后 `/agent/run` 就走**你的**模型，而不是 demo 的脚本 provider。三个端点——`POST /model/config` 下发、`GET` 读状态、`DELETE` 清除。配置只存进程内存，重启即回到脚本。响应里的 `provider` 是唯一权威：`scripted` 表示没接上，`real:<vendor>:<model>` 才是真接上了。

**解决什么。** 原来这里有一个断层——`/model/*/probe` 只做装配自检（不发真实请求），`/agent/run` 一直跑脚本 provider。用户在面板填了自己的模型，跑到方案里却还在看回显，而且看不出来。补上这段之后，「链路能跑通」和「我的模型能跑通」才是两件可分辨的事：配之前验前者，配之后验后者。

**不做什么。** 不落盘（把明文 key 写进文件不可接受，这只是本地演示工具）；不回显完整 key（GET 只给后四位，避免截图和日志二次泄露）；不做多租户（配置是进程级，一个 demo 进程服务一个人）；不做「真模型失败时兜底成脚本」（静默回退会让人以为配好了，其实一次都没通）；不代理生产凭证管理（生产该由服务端持有凭证，浏览器根本看不到 key）。

#### SDK 用法

```python
# runnable
import os

from apexpilot.providers import OpenAICompatibleProvider

# 面板做的事，本质上就是这一行：把凭证交给 provider，然后让 Agent 用它。
# demo_server 只是把这一步搬到 HTTP 上，好让浏览器能改。
provider = OpenAICompatibleProvider(
    # 这个片段不依赖真实凭证：给一个明显假的，只验证装配
    api_key=os.environ.get("DEEPSEEK_API_KEY") or "sk-runnable-demo",
    model="deepseek-chat",
    base_url="https://api.deepseek.com",
    vendor="deepseek",
)
print(provider.model_id)  # deepseek:deepseek-chat
```

#### HTTP 用法

```bash
# 0) 先拿一个能聊天的凭证（demo 用 dev-token）
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# 1) 当前状态：没配过就一直是 scripted
curl -s localhost:8000/model/config -H "authorization: Bearer $TOKEN"
# => {"configured":false,"provider":"scripted","note":"未配置：/agent/run 走 demo 脚本 provider..."}

# 2) 下发配置。响应只回后四位，完整 key 不出服务端
curl -s -X POST localhost:8000/model/config \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"kind":"openai-compat","vendor":"deepseek","model":"deepseek-chat",
       "base_url":"https://api.deepseek.com","api_key":"sk-xxxxxxxxxxxxxxxx"}'
# => {"configured":true,"provider":"real:deepseek:deepseek-chat","key_hint":"***xxxx",...}

# 3) 现在 /agent/run 走的是你的模型。它失败会如实报 502，不会静默退回脚本
curl -s -X POST localhost:8000/agent/run \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"text":"你好"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["provider"])'
# => real:deepseek:deepseek-chat

# 4) 清除，回到脚本 provider（重启 demo_server 也会回到这里）
curl -s -X DELETE localhost:8000/model/config -H "authorization: Bearer $TOKEN"
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `kind` | `string` | 否 | 协议族，只接受 openai-compat 或 anthropic；决定用哪个真实适配器<br>例：`"openai-compat"` |
| `vendor` | `string` | 否 | 只影响 model_id 前缀与计量归属，适配器不预设供应商<br>例：`"deepseek"` |
| `model` | `string` | 是 | 发给端点的 model 字段，不能为空<br>例：`"deepseek-chat"` |
| `base_url` | `string` | 是 | 端点根地址，必须带 http:// 或 https:// 前缀<br>例：`"https://api.deepseek.com"` |
| `api_key` | `string` | 是 | 凭证。只发给本地 demo_server，响应里只回后四位<br>例：`"sk-xxxxxxxxxxxxxxxx"` |
| `timeout` | `number` | 否 | 单次调用超时，0.5–300 秒；默认 30（180 秒会让面板以为卡死）<br>例：`"30"` |
| `max_tokens` | `integer` | 否 | 仅 anthropic 协议使用；该协议不传就是 400<br>例：`"4096"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `configured` | `boolean` | 否 | 是否有生效中的配置；**不要**拿它推断「模型通了」，看 provider |
| `provider` | `string` | 否 | 唯一权威。`scripted` = 还在跑脚本；`real:<vendor>:<model>` = 真的接上了 |
| `model_id` | `string` | 否 | 下发成功时返回，形如 <vendor>:<model> |
| `capabilities.supports_tools` | `boolean` | 否 | 协议能力声明；真模型是否真的会调工具要跑一次 /agent/run 才知道 |
| `key_hint` | `string` | 否 | 后四位。完整 key 永远不出服务端 |
| `note` | `string` | 否 | 说明配置只存进程内存、重启即失效 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_400` | api_key 为空 | 传 api_key="" 后运行 —— 不填就没法真调，要清除配置请用 DELETE |
| `HTTP_400` | base_url 缺少 http:// 或 https:// 前缀 | 把 base_url 改成 api.deepseek.com 后运行 |
| `HTTP_400` | kind 不在 openai-compat / anthropic 里 | 传 kind="gemini" 后运行 |
| `MODEL_UPSTREAM` | 真模型调用失败（401 / 超时 / 模型不存在），HTTP 502 | 配一个错的 key 再跑 /agent/run —— 它会如实报错，不会退回脚本假装成功 |

相关：`model.openai-compat`、`model.anthropic`、`agentkit.agent-run`、`model.invoke`

<a id="modelsse"></a>

### 模型调用（真 SSE）

- 标识：`model.sse`
- 状态：**可用**

**是什么。** 经 ModelGateway 发起流式调用，并把 Provider 的每一片**即刻**推给客户端（`text/event-stream`）。帧类型三种：`chunk` / `done` / `error`，每帧到达时刻就是时间轴上的时刻。

**解决什么。** 聚合返回看着够用，但它把两个问题藏起来了。其一，**首字延迟**：用户要等整段生成完才看到第一个字，感知上是「卡住了」。其二，**中断的代价**：客户端想停时，服务端往往已经算完并结算了用量——聚合端点做不到「停在半路」。真 SSE 让这两件事都变成可观测的：首帧何时到、中止发生在第几帧。

**不做什么。** 不做断线续推（`Last-Event-ID` 重放）——那需要事件持久化，属于事件网关（Q-13）；不做多路复用（一个 HTTP 连接只跑一个流）；不在流中做内容安全过滤（过滤需要完整文本，与流式天然冲突）。

#### SDK 用法

```python
# 服务端就是「拿一个异步生成器喂给 Response.stream_response」，
# 剩下的事（分块 + flush）由 ASGI 层与宿主负责，SDK 不再包一层。
import asyncio

from apexpilot.adapters.http import Response


async def events():
    for index, piece in enumerate(["你", "好", "呀"]):
        yield f'event: chunk\ndata: {{"index": {index}, "text": "{piece}"}}\n\n'.encode()
    yield b'event: done\ndata: {"chunks": 3}\n\n'


async def main() -> None:
    response = Response.stream_response(
        events(),
        headers={
            "content-type": "text/event-stream; charset=utf-8",
            "cache-control": "no-cache",
            # 反代默认会 buffer，不写这一行流会被攒成一坨
            "x-accel-buffering": "no",
        },
    )
    assert response.stream is not None
    async for chunk in response.stream:
        print(chunk.decode().split("\n")[0])


asyncio.run(main())
# event: chunk
# event: chunk
# event: chunk
# event: done
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# -N 关掉 curl 自己的输出缓冲，否则你看不出「一片一片到」
curl -sN -X POST localhost:8000/model/stream/sse \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"model":"smart","message":"数三个数","delay_ms":200}'
# event: chunk                        ← 约 0ms
# data: {"index":0,"text":"[demo/"}
#
# event: chunk                        ← 约 200ms
# data: {"index":1,"text":"smart]"}
# ...
# event: done                         ← 约 800ms
# data: {"model":"smart","text":"[demo/smart] 收到：数三个数","chunks":4,
#        "usage":{"input_tokens":12,"output_tokens":8,"total_tokens":20}}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `model` | `string` | 否 | 路由名。与 invoke 相同，走同一套路由与配额判定<br>例：`"smart"` |
| `message` | `string` | 是 | 用户输入<br>例：`"数三个数"` |
| `delay_ms` | `integer` | 否 | 每片之间的服务端停顿（0..2000），只服务演示；生产里这个间隔由模型速度决定<br>例：`200` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `frames` | `array<object>` | 否 | 收到的全部帧，含 event 名、data 与到达时刻 at |
| `gap_ms` | `integer` | 否 | 首帧与末帧的到达间隔。**大于零才是真推流**——攒完再写时它约等于 0 |
| `event` | `string` | 否 | chunk（增量文本）/ done（收尾与用量）/ error（头已发出后的失败） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_400` | message 为空（在发头之前就拒绝，所以还能返回正常状态码） | 把 message 留空后运行 |
| `HTTP_401` | 未携带凭证 | 清掉试验台登录态后运行 |
| `stream_error` | 流中途出错（此时 HTTP 头已发出，只能用事件告知） | 服务端 Provider 在产流过程中抛错 |

相关：`model.stream`、`model.invoke`

<a id="modelstream"></a>

### 模型调用（流式）

- 标识：`model.stream`
- 状态：**可用**

**是什么。** 经 ModelGateway 发起流式调用，逐片拿到增量文本；网关在流结束、调用方中断、provider 抛错三种退出路径上都结算用量。

**解决什么。** 流式最容易被记漏账——调用方点了「停止」就走了，token 却已经花掉。网关用 try/finally 覆盖全部三条退出路径，账本与拦截用的是同一个数，配额才不会被「故意中断」刷穿。

**不做什么。** 本端点**不推流**：它回的是聚合结果（`chunks` 数组），适合脚本断言与回归。要边收边处理请用 `model.sse`（`POST /model/stream/sse`）——两条路共用同一个 `ModelGateway.astream`，路由/配额/结算完全一致，只差传输形状。不做断线续推（`Last-Event-ID` 重放），那属于事件网关（Q-13）。

#### SDK 用法

```python
import asyncio

from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import BaseModelProvider, ModelChunk, Usage
from apexpilot.gateway.model import ModelGateway, ModelRoute
from apexpilot.kernel.policy import Principal


class PiecesProvider(BaseModelProvider):
    @property
    def model_id(self) -> str:
        return "demo/pieces"

    async def _astream(self, messages, *, tools, **options):
        for index, piece in enumerate(["你", "好", "呀"]):
            last = index == 2
            yield ModelChunk(
                delta_text=piece,
                usage=Usage(input_tokens=4, output_tokens=3) if last else None,
                finish_reason="stop" if last else None,
            )


gateway = ModelGateway([ModelRoute("smart", PiecesProvider())])
principal = Principal(subject_id="alice", scopes=frozenset({"model:invoke"}))


async def main() -> None:
    stream = gateway.astream(principal, "smart", [Message.user("打个招呼")])
    async for chunk in stream:
        print(chunk.delta_text, end="", flush=True)   # 你好呀
    print()


asyncio.run(main())
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/model/stream \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"model":"smart","message":"数三个数"}'
# => {"chunks":["[demo/","smart]"," 收到：数","三个数"],"text":"...",
#     "streamed":false,"sse_endpoint":"/model/stream/sse"}

# streamed=false 表示「本端点返回聚合体」，不再表示「宿主做不到流式」；
# 真推流看 model.sse（curl -N 能看到一片一片到）
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `model` | `string` | 否 | 路由名。与 invoke 相同，走同一套路由与配额判定<br>例：`"smart"` |
| `message` | `string` | 是 | 用户输入<br>例：`"数三个数"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `chunks` | `array<string>` | 否 | 各片增量文本 |
| `text` | `string` | 否 | 拼接后的完整文本 |
| `usage.total_tokens` | `integer` | 否 | 来自最后一片的非空 usage；全程没有则为 0 |
| `streamed` | `boolean` | 否 | 聚合端点恒为 false——它表示「本端点返回聚合体」，不代表宿主做不到流式。真流式见 model.sse |
| `sse_endpoint` | `string` | 否 | 真 SSE 端点路径（`/model/stream/sse`） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_404` | 路由名不存在 | 把 model 改成 nope 后运行 |
| `HTTP_403` | 缺少该路由要求的 scope | 把 model 改成 premium |
| `HTTP_429` | 超出配额 | 配额用尽后运行 |

相关：`model.invoke`、`model.quota`

<a id="modelanthropic"></a>

### Anthropic Messages 协议适配器

- 标识：`model.anthropic`
- 状态：**灰度**

**是什么。** 内置一份零依赖的 `ModelProvider` 实现，认的是 **Anthropic Messages 协议**（`POST /v1/messages`、`x-api-key` 头、SSE 命名事件、`tool_use` / `tool_result` content block）。

**解决什么。** 它不能靠 `base_url` 复用 OpenAI 适配器，因为四处结构不同且每处都有坑：`system` 是顶层字段（塞进 messages 直接 400）；SSE 是 `message_start` / `content_block_delta` 这类命名事件；工具声明叫 `input_schema`、参数叫 `input`；**同一轮的多个 `tool_result` 必须合并进同一条 user 消息**。最后一条最阴——它不报错，只是模型开始胡答。

**不做什么。** 不绑定任何厂商（端点 / 模型 / 凭证 / 计量归属全由宿主传）；不做重试（归上层 engine）；不假装支持多模态（图片块被丢弃，`supports_vision` 保持 False）；不实现 prompt caching / batch / 文件上传这些 Messages 之外的能力。

#### SDK 用法

```python
import asyncio
import os

from apexpilot.agentkit import Agent
from apexpilot.agentkit.message import Message
from apexpilot.providers import AnthropicProvider

provider = AnthropicProvider(
    api_key=os.environ["ANTHROPIC_API_KEY"],
    model="claude-3-5-sonnet-latest",
    max_tokens=1024,        # 这个协议必填，不传直接 400
    vendor="anthropic",     # → model_id: anthropic:claude-3-5-sonnet-latest
)

agent = Agent(name="q", instructions="用一句话回答用户。", model=provider)
result = asyncio.run(agent.run([Message.user("你好")]))
print(result.message.text, result.usage.total_tokens)

# 走网关（配额/计费）：model=gateway.provider_for(principal, "smart")
```

#### HTTP 用法

```bash
curl -s localhost:8000/model/anthropic/probe \
  -H 'content-type: application/json' \
  -d '{"model":"claude-3-5-sonnet-latest","vendor":"acme","max_tokens":1024}'
# => {"model_id":"acme:claude-3-5-sonnet-latest","max_tokens":1024,
#     "capabilities":{"supports_tools":true,"supports_streaming":true,...},
#     "configured":false,"note":"装配自检：未发真实请求"}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `model` | `string` | 否 | 发给端点的 model 字段<br>例：`"claude-3-5-sonnet-latest"` |
| `base_url` | `string` | 否 | 端点根地址；适配器会拼成 {base_url}/v1/messages<br>例：`"https://api.anthropic.com"` |
| `vendor` | `string` | 否 | 只影响 model_id 前缀与计量归属<br>例：`"anthropic"` |
| `max_tokens` | `integer` | 否 | 这个协议必填；构造期定默认值，单次可覆盖<br>例：`"1024"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `model_id` | `string` | 否 | 形如 <vendor>:<model> |
| `max_tokens` | `integer` | 否 | 实际会发给端点的上限 |
| `capabilities.supports_tools` | `boolean` | 否 | 协议支持工具调用 |
| `configured` | `boolean` | 否 | 环境里有没有 ANTHROPIC_API_KEY；只影响探针这一行的报告，**不代表能不能真调** —— 真调用由 `model.runtime-config` 下发的配置决定 |
| `note` | `string` | 否 | 明确写出这是装配自检、未发真实请求 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_400` | model 为空 | 把 model 改成空格后运行 |
| `HTTP_400` | max_tokens 非正整数 | 传 max_tokens=0 后运行 |

相关：`model.runtime-config`、`model.openai-compat`、`model.invoke`、`agentkit.agent-run`

<a id="modelopenai-compat"></a>

### OpenAI 兼容协议适配器

- 标识：`model.openai-compat`
- 状态：**灰度**

**是什么。** 内置一份零依赖的 `ModelProvider` 实现，认的是 **OpenAI 兼容协议**（`POST {base_url}/chat/completions`、SSE 分帧、tool_calls 按 index 分片累积、`stream_options.include_usage`）。DeepSeek / 通义 / 月之暗面 / vLLM / Ollama / one-api 对外都是这套，一份实现覆盖一片。

**解决什么。** 宿主自己写适配器的成本不在「发 HTTP 请求」，而在三件反复踩的事上——流式 tool_calls 参数是逐字符分片的；usage 不显式索取就恒为 0（配额统计直接作废）；重试放错层会让一次请求在账本上变成多次消耗。把它们固定一份，比每个宿主各踩一遍划算。

**不做什么。** 不绑定任何厂商（端点 / 模型 / 凭证 / 计量归属全由宿主传，换供应商只改三个参数）；不做重试（重试归上层 engine，适配器自己重试会掩盖真实失败率并放大计费）；不假装支持多模态（图片/音频块被显式丢弃，`supports_vision/audio` 保持 False）；非兼容协议的厂商仍需宿主自己实现 `ModelProvider`。

#### SDK 用法

```python
import asyncio
import os

from apexpilot.agentkit import Agent
from apexpilot.agentkit.message import Message
from apexpilot.providers import OpenAICompatibleProvider

provider = OpenAICompatibleProvider(
    api_key=os.environ["DEEPSEEK_API_KEY"],
    model="deepseek-chat",
    base_url="https://api.deepseek.com",   # 换成任何兼容端点
    vendor="deepseek",                     # → model_id: deepseek:deepseek-chat
)
print(provider.model_id)                   # deepseek:deepseek-chat
print(provider.capabilities.supports_tools)  # True

agent = Agent(name="q", instructions="用一句话回答用户。", model=provider)
result = asyncio.run(agent.run([Message.user("你好")]))
print(result.message.text, result.usage.total_tokens)

# 想连网关（配额/计费）就再包一层：model=gateway.provider_for(principal, "smart")
```

#### HTTP 用法

```bash
curl -s localhost:8000/model/openai-compat/probe \
  -H 'content-type: application/json' \
  -d '{"model":"deepseek-chat","base_url":"https://api.deepseek.com","vendor":"deepseek"}'
# => {"model_id":"deepseek:deepseek-chat","vendor":"deepseek",
#     "capabilities":{"supports_tools":true,"supports_streaming":true,...},
#     "configured":false,"note":"装配自检：未发真实请求（demo 没有供应商凭证）"}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `model` | `string` | 否 | 发给端点的 model 字段<br>例：`"deepseek-chat"` |
| `base_url` | `string` | 否 | 兼容端点根地址；适配器会拼成 {base_url}/chat/completions<br>例：`"https://api.deepseek.com"` |
| `vendor` | `string` | 否 | 只影响 model_id 前缀与计量归属，不参与请求<br>例：`"deepseek"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `model_id` | `string` | 否 | 形如 <vendor>:<model>；默认 vendor 是 openai-compat（适配器不知道对面是谁就如实报） |
| `capabilities.supports_tools` | `boolean` | 否 | 协议支持工具调用；真能否用取决于具体端点 |
| `capabilities.supports_vision` | `boolean` | 否 | 恒为 false —— 适配器会丢弃图片块，不假装支持多模态 |
| `configured` | `boolean` | 否 | 环境里有没有 OPENAI_API_KEY；只影响探针这一行的报告，**不代表能不能真调** —— 真调用由 `model.runtime-config` 下发的配置决定 |
| `note` | `string` | 否 | 明确写出这是装配自检、未发真实请求 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_400` | model 为空 | 把 model 改成空格后运行 |
| `HTTP_400` | base_url 非法 | 传一个不含 scheme 的地址（如 api.deepseek.com） |

相关：`model.runtime-config`、`model.invoke`、`agentkit.agent-run`、`model.provider`
