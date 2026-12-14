<!-- 本文件由 sdk/workbench/scripts/gen-docs.mjs 从 sdk/workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# model

共 17 项：可用 15 / 灰度 2。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [模型响应缓存](#modelcache) | 可用 | 用 CachingProvider 给任意 ModelProvider 包一层缓存。默认关闭；带工具、高温、多模态的请求永不缓存；流式按原块边界回放，命中时逐块到达的节奏与真实调用一致。 |
| [调用方给定候选序列](#modelexplicit-chain) | 可用 | ainvoke_over / astream_over 收下宿主已经排好的候选序列，按顺序尝试；准入、重试、熔断、降级与结算仍由网关负责。 |
| [多模型回退](#modelfallback) | 可用 | 用 FallbackProvider 把多个 ModelProvider 串起来，前一个失败按顺序换下一个。哪些错误值得换模型由宿主注入的谓词决定；不传谓词就永不回退。model_id 报主模型的标识，capabilities 取主模型而不是并集。 |
| [空闲超时与总超时](#modelidle-timeout) | 可用 | 用 IdleTimeoutProvider 给任意 ModelProvider 的流加两道时限——连续多久没有新数据（idle_timeout）与整次调用最多用多久（total_timeout）。两者都用 ModelTimeoutError，但错误文本分别写「连续 Ns 没有新数据」和「总时长 Ns 用尽」。 |
| [模型调用（非流式）](#modelinvoke) | 可用 | 经 ModelGateway 发起一次非流式模型调用，返回文本、结束原因与 token 用量。 |
| [工具名清洗与 base_url 规范化](#modelname-normalization) | 可用 | 把工具 id 压成模型 API 能接受的函数名（冒号换成下划线、点换成双下划线，非法字符换 _，数字开头补 tool_ 前缀，最后截断到 64 字符）；把误填成完整端点的 base_url 剥回 base。两者都在构造或调用期自动做，不依赖宿主记得写。 |
| [Agent 走模型网关](#modelprovider) | 可用 | 把「某主体 × 某路由」绑成一个 ModelProvider 形状的视图，交给 Agent(model=...)。此后 agent 的每一轮模型调用都走网关的准入（路由 → scope → 配额）与结算（账本 + 计量），调用方拿到的 usage 与账本记的是同一份。 |
| [配额状态](#modelquota) | 可用 | 查看当前主体各档配额的已用量、上限、剩余与窗口长度；窗口口径与累计口径并列显示。 |
| [单独使用的准入与结算](#modelquota-standalone) | 可用 | check_quota(policy, ledger, principal, now=...) 与 record_usage(policy, ledger, principal, usage, now=...) 两个函数，就是 ModelGateway 准入与结算用的那两份判断，可以脱离网关单独调用。 |
| [思考内容（reasoning_content）](#modelreasoning) | 可用 | 解析 SSE 里的 reasoning_content（思考 / 思维链），聚合后单独放进 Message.meta['reasoning_content']，不进正文；下一轮请求时由 OpenAI 兼容适配器原样写回 assistant 消息。 |
| [供应商私有参数透传](#modelrequest-passthrough) | 可用 | 非保留的 options 原样写进请求体（enable_thinking / thinking_budget / search_options 这类各家私有的开关），保留键（model / messages / stream / stream_options / tools）由适配器保证不被覆盖，值为 None 的项直接不写。 |
| [韧性（重试 / 降级 / 熔断）](#modelresilience) | 可用 | 网关级的三件韧性：按可重试错误退避重试、沿显式链降级、按 provider 模型独立熔断。三件事共用一条调用链，默认全关。 |
| [运行时模型配置（接你自己的模型）](#modelruntime-config) | 可用 | 在面板上把 `kind` / `base_url` / `model` / `api_key` 下发给 demo_server，之后 `/agent/run` 就走**你的**模型，而不是 demo 的脚本 provider。三个端点——`POST /model/config` 下发、`GET` 读状态、`DELETE` 清除。配置只存进程内存，重启即回到脚本。响应里的 `provider` 是唯一权威：`scripted` 表示没接上，`real:<vendor>:<model>` 才是真接上了。 |
| [模型调用（真 SSE）](#modelsse) | 可用 | 经 ModelGateway 发起流式调用，并把 Provider 的每一片**即刻**推给客户端（`text/event-stream`）。帧类型三种：`chunk` / `done` / `error`，每帧到达时刻就是时间轴上的时刻。 |
| [模型调用（流式）](#modelstream) | 可用 | 经 ModelGateway 发起流式调用，逐片拿到增量文本；网关在流结束、调用方中断、provider 抛错三种退出路径上都结算用量。 |
| [Anthropic Messages 协议适配器](#modelanthropic) | 灰度 | 内置一份只用标准库的 `ModelProvider` 实现，认的是 **Anthropic Messages 协议**（`POST /v1/messages`、`x-api-key` 头、SSE 命名事件、`tool_use` / `tool_result` content block）。 |
| [OpenAI 兼容协议适配器](#modelopenai-compat) | 灰度 | 内置一份只用标准库的 `ModelProvider` 实现，认的是 **OpenAI 兼容协议**（`POST {base_url}/chat/completions`、SSE 分帧、tool_calls 按 index 分片累积、`stream_options.include_usage`）。DeepSeek / 通义 / 月之暗面 / vLLM / Ollama / one-api 对外都是这套，一份实现覆盖一片。 |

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

<a id="modelexplicit-chain"></a>

### 调用方给定候选序列

- 标识：`model.explicit-chain`
- 状态：**可用**

**是什么。** ainvoke_over / astream_over 收下宿主已经排好的候选序列，按顺序尝试；准入、重试、熔断、降级与结算仍由网关负责。

**解决什么。** 路由表里的 fallbacks 是装配期的静态链，而真实项目里「这次该试哪几个模型」常常是运行期算出来的：按消息里有没有图片过滤掉纯文本模型、避开最近连续失败的模型、按租户套餐降档。这些是宿主的业务策略，SDK 不该替它决定；而「被受理了没有、花了多少、失败了换不换」对任何序列都是同一套规则，也不该每个宿主各写一遍。两条路径的差别只有这样一处，ModelRoute 的其它字段（requires_scope / retry / breaker）在显式序列上同样生效。

**不做什么。** 不替宿主挑候选（为什么挑这几个是它的业务）；不把显式序列注册进路由表（那会让路由表随请求增长）；不在已产出 chunk 后换候选——换了下游会收到两段不连续的文本，astream_over 会抛 StreamInterruptedError 而不是悄悄重来。

#### SDK 用法

```python
# runnable: 本片段自包含，test_docs_snippets.py 会真跑一遍
import asyncio

from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import BaseModelProvider, ModelChunk, ModelRateLimitedError
from apexpilot.gateway.model import ModelGateway, ModelRoute
from apexpilot.kernel.policy import Principal


class Provider(BaseModelProvider):
    def __init__(self, model_id: str, *, limited: bool = False) -> None:
        self._model_id = model_id
        self._limited = limited

    @property
    def model_id(self) -> str:
        return self._model_id

    async def _astream(self, messages, *, tools=(), **options):
        if self._limited:
            raise ModelRateLimitedError("这家限流了")
        yield ModelChunk(delta_text="ok", finish_reason="stop")


# 路由不必登记在表里：它们是宿主按请求现造的
gateway = ModelGateway([ModelRoute("default", Provider("vendor/default"))])
chain = [
    ModelRoute("cheap", Provider("vendor/small", limited=True)),
    ModelRoute("strong", Provider("vendor/big")),
]
principal = Principal(subject_id="alice")

response = asyncio.run(gateway.ainvoke_over(principal, chain, [Message.user("hi")]))
print(response.message.text)  # ok —— 第一跳限流属可回退，自动落到第二跳
```

#### HTTP 用法

```bash
# 没有独立 HTTP 端点：候选序列由宿主按请求现造，演示服务里的 /model/* 面板演示的是
# 静态路由表。验证方式见 tester.commands；行为由 sdk/tests/test_model_gateway.py 钉住。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `chain` | `array` | 是 | 调用方排好的 ModelRoute 序列，顺序即尝试顺序；不能为空，路由名必须唯一<br>例：`"[ModelRoute(\"cheap\", small), ModelRoute(\"strong\", big)]"` |
| `principal` | `Principal` | 是 | 调用主体，准入与结算都用它（scope 检查也在这里） |
| `messages` | `array` | 是 | 消息序列，交给每跳的 provider |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `response` | `ModelResponse` | 否 | ainvoke_over 的返回；astream_over 返回异步迭代器，产出 ModelChunk |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `ValueError` | 候选序列不能为空 / 路由名必须唯一 | ainvoke_over(principal, [], messages) 或序列里出现同名路由 |
| `StreamInterruptedError` | 已产出过 chunk，不能再换候选 | astream_over 消费过程中当前跳失败且后面还有候选 |
| `QuotaExceededError` | 某一跳超出配额 | 降级到下一跳时该跳自身超配额（降级不绕开准入） |

相关：`model.provider`、`model.resilience`、`model.quota`

<a id="modelfallback"></a>

### 多模型回退

- 标识：`model.fallback`
- 状态：**可用**

**是什么。** 用 FallbackProvider 把多个 ModelProvider 串起来，前一个失败按顺序换下一个。哪些错误值得换模型由宿主注入的谓词决定；不传谓词就永不回退。model_id 报主模型的标识，capabilities 取主模型而不是并集。

**解决什么。** 单模型不可用时的降级是刚需，但「替宿主决定哪些错误该换模型」是 SDK 不该做的事——限流该重试、上下文超限换了也没用、内容安全拦截换一个模型反而更糟，各家的判定还都不一样。猜错比不猜更糟：把「上下文超限」当可回退，会连着三个模型全失败，最后报一个跟真实原因无关的「全部失败」。所以默认谓词返回 False，构造出来的实例行为与直接用主模型完全一致。on_fallback 让宿主能发事件、记日志、累加指标——不换模型的原因和换了几次都留得下证据。capabilities 取主模型而非并集，则是因为并集会骗上层：声称支持视觉，而主模型并不支持。

**不做什么。** 不自带重试与退避（同一次调用内部不重试，只换下一个候选）；不判断哪些错误可回退（宿主注入谓词）；不做健康检查与熔断（那是 gateway 的 BreakerPolicy）；不合并候选的能力声明；不在候选间做负载均衡。

#### SDK 用法

```python
# runnable: 本片段自包含，test_docs_snippets.py 会真跑一遍
from apexpilot.agentkit import BaseModelProvider, ModelChunk, ModelRateLimitedError
from apexpilot.providers import FallbackProvider


class Primary(BaseModelProvider):
    @property
    def model_id(self) -> str:
        return "vendor-a:big"

    async def _astream(self, messages, *, tools=(), **options):
        raise ModelRateLimitedError("限流")
        yield  # 让它是异步生成器


class Backup(BaseModelProvider):
    @property
    def model_id(self) -> str:
        return "vendor-b:small"

    async def _astream(self, messages, *, tools=(), **options):
        yield ModelChunk(delta_text="备用模型答复")


provider = FallbackProvider(
    [Primary(), Backup()],
    # 只在这类错误上换模型；不传就是永不回退
    should_fallback=lambda exc: isinstance(exc, ModelRateLimitedError),
    on_fallback=lambda index, model, exc: print(f"第 {index} 个 {model} 失败：{exc}"),
)
print(provider.model_id)  # vendor-a:big —— 计量与日志看到的是「本来想用哪个」
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/agent/model-fallback -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{}'
# => {"text":"备用模型答复","calls":["vendor-a:big","vendor-b:small",...],
#     "without_predicate":{"raised":"ModelRateLimitedError: 演示：主模型限流"}}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `candidates` | `array` | 是 | 候选 provider，第一个是主模型，顺序即优先级；不能为空<br>例：`"[primary, backup]"` |
| `should_fallback` | `function` | 否 | 判断异常是否值得换模型；不传即永不回退<br>例：`"lambda e: isinstance(e, ModelRateLimitedError)"` |
| `on_fallback` | `function` | 否 | 换模型时的回调，入参 (候选索引, 刚失败的模型, 异常)<br>例：`"lambda i, model, e: logger.warning(...)"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `model_id` | `string` | 否 | 主模型的标识（不是当前实际回答的那个） |
| `capabilities` | `object` | 否 | 取主模型的能力声明，不取并集 |
| `candidates` | `integer` | 否 | 候选数量 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `ValueError` | FallbackProvider 至少需要一个候选模型 | 构造 FallbackProvider([]) |
| `AllModelsFailedError` | N 个候选模型全部失败 —— 逐个列出每次的异常 | 所有候选都抛错且谓词判定可回退 |

相关：`model.idle-timeout`、`model.quota`、`model.resilience`

<a id="modelidle-timeout"></a>

### 空闲超时与总超时

- 标识：`model.idle-timeout`
- 状态：**可用**

**是什么。** 用 IdleTimeoutProvider 给任意 ModelProvider 的流加两道时限——连续多久没有新数据（idle_timeout）与整次调用最多用多久（total_timeout）。两者都用 ModelTimeoutError，但错误文本分别写「连续 Ns 没有新数据」和「总时长 Ns 用尽」。

**解决什么。** 一个慢但一直在吐字的模型和一个彻底卡死的模型，症状都是「请求不返回」，但处置完全相反：前者该等（或大幅放宽），后者该立刻换模型。只包一层 asyncio.timeout 分不出这两件事，于是超时就成了一笔说不清的账。拆开之后，idle 触发说明对面断了，total 触发说明这个模型就是慢——错误文本里直接写清，不用再去猜。构造期还校验 total >= idle：不然总时长会在第一次空闲判定之前就用尽，idle 配置形同虚设。

**不做什么。** 不重试（超时就抛，重试由 FallbackProvider 或 gateway 的 RetryPolicy 负责）；不主动断开上游连接以外的副作用（没有额外资源要清理）；不改流的内容与分片边界；不提供「自适应超时」（那需要按历史延迟建模，会引入不可预测行为）。

#### SDK 用法

```python
# runnable: 本片段自包含，test_docs_snippets.py 会真跑一遍
import asyncio

from apexpilot.agentkit import BaseModelProvider, Message, ModelChunk, ModelTimeoutError
from apexpilot.providers import IdleTimeoutProvider


class Slow(BaseModelProvider):
    @property
    def model_id(self) -> str:
        return "vendor:slow"

    async def _astream(self, messages, *, tools=(), **options):
        yield ModelChunk(delta_text="第一片")
        await asyncio.sleep(1.0)  # 卡住，不让后面的片到
        yield ModelChunk(delta_text="第二片")


provider = IdleTimeoutProvider(Slow(), idle_timeout=0.2, total_timeout=30.0)
print(provider.model_id)  # 透传内层标识
# 真跑时：连续 0.2s 没有新数据就抛 ModelTimeoutError
try:
    asyncio.run(provider.ainvoke([Message.user("你好")]))
except ModelTimeoutError as exc:
    print(exc)  # 连续 0s 没有新数据（模型 vendor:slow）
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/agent/model-idle-timeout -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{}'
# => {"idle":{"error":"连续 0s 没有新数据（模型 vendor:slow）"},
#     "total":{"error":"总时长 0s 用尽（模型 vendor:chatty）"},
#     "config_rejected":"total_timeout(0.1) 小于 idle_timeout(0.5)：..."}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `idle_timeout` | `number` | 否 | 连续多少秒没有新数据就判超时，默认 60，必须为正<br>例：`30` |
| `total_timeout` | `number` | 否 | 整次调用最多多少秒，默认 None（不限）；给了就必须不小于 idle_timeout<br>例：`120` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `model_id` | `string` | 否 | 内层 provider 的标识，原样透传 |
| `capabilities` | `object` | 否 | 内层 provider 的能力声明，原样透传 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `ValueError` | idle_timeout 必须为正数 | 构造 IdleTimeoutProvider(p, idle_timeout=0) |
| `ValueError` | total_timeout(0.1) 小于 idle_timeout(0.5)：总时长会在第一次空闲判定前就用尽，idle 配置形同虚设 | 构造 IdleTimeoutProvider(p, idle_timeout=0.5, total_timeout=0.1) |
| `ModelTimeoutError` | 连续 Ns 没有新数据（模型 xxx） | 两个分片之间的间隔超过 idle_timeout |
| `ModelTimeoutError` | 总时长 Ns 用尽（模型 xxx） | 整次调用累计耗时超过 total_timeout |

相关：`model.fallback`、`model.stream`、`model.resilience`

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

<a id="modelname-normalization"></a>

### 工具名清洗与 base_url 规范化

- 标识：`model.name-normalization`
- 状态：**可用**

**是什么。** 把工具 id 压成模型 API 能接受的函数名（冒号换成下划线、点换成双下划线，非法字符换 _，数字开头补 tool_ 前缀，最后截断到 64 字符）；把误填成完整端点的 base_url 剥回 base。两者都在构造或调用期自动做，不依赖宿主记得写。

**解决什么。** 这两件事的共同点是「宿主不写、SDK 不写，就只能以线上 400/404 的形式暴露，而且症状跟真实原因无关」。插件工具名 <owner>__<plugin>__<tool> 很容易超 64 字符、还可能以 uuid 数字开头，DeepSeek 这类严格实现直接 400。base_url 写成完整端点则会拼出 .../chat/completions/chat/completions 变成 404，偏偏宿主自己的「测试连接」能通过（那一侧自己判了一次 endswith），于是成了「测试通过、一用就 404」。补前缀必须在截断之前——反过来会让 64 字符的数字开头名变成 69 字符，撞穿 {1,64} 硬校验。

**不做什么。** 不为撞名加哈希后缀（纯中文工具名清洗后都变成 tool，SDK 不引入后缀：那会改变名字语义且与宿主侧不一致，命名责任在宿主）；不还原原始名（映射不可逆，反向靠 ToolRegistry.alias_map）；不改 base_url 的版本段（/v1 保留）；不发探测请求验证 URL 可用。

#### SDK 用法

```python
# runnable: 本片段自包含，test_docs_snippets.py 会真跑一遍
from apexpilot.kernel.context import TOOL_NAME_MAX, flatten_tool_name
from apexpilot.providers.openai_compat import normalize_base_url

print(flatten_tool_name("builtin.read_file"))            # builtin__read_file
print(flatten_tool_name("plugin:acme.crm/lookup v2"))    # plugin_acme__crm_lookup_v2
print(flatten_tool_name("订单查询工具"))                   # tool（非法字符全被替换）
print(TOOL_NAME_MAX)                                     # 64

# 控制台常把完整端点展示成 base_url，这里剥回 base，保留 /v1
print(normalize_base_url("https://openrouter.ai/api/v1/chat/completions"))
# https://openrouter.ai/api/v1
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/agent/model-normalization -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{}'
# => {"tool_names":[{"id":"builtin.read_file","flattened":"builtin__read_file","length":18},...],
#     "base_urls":[{"input":"https://x/openai/completions","output":"https://x/openai"},...],
#     "provider_base_url":"https://x/api/v1"}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `tool_id` | `string` | 是 | 工具 id（namespace.name 或 kind:owner.name 形态）<br>例：`"plugin:acme.crm/lookup v2"` |
| `base_url` | `string` | 否 | 模型配置里的 base_url，可能被误填成完整端点<br>例：`"https://openrouter.ai/api/v1/chat/completions"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `flattened` | `string` | 否 | 清洗后的函数名，满足 ^[a-zA-Z0-9_-]{1,64}$ |
| `length` | `integer` | 否 | 清洗后的长度，永不超过 64 |
| `provider.base_url` | `string` | 否 | 适配器实际使用的 base（已剥掉端点），排查 404 时可直接看 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `ToolRegistryError` | 清洗后撞名（例如两个纯中文工具名都变成 tool） | 工具 id 用中文命名 |

相关：`model.openai-compat`、`model.request-passthrough`、`agentkit.tool-from-schema`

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

<a id="modelquota-standalone"></a>

### 单独使用的准入与结算

- 标识：`model.quota-standalone`
- 状态：**可用**

**是什么。** check_quota(policy, ledger, principal, now=...) 与 record_usage(policy, ledger, principal, usage, now=...) 两个函数，就是 ModelGateway 准入与结算用的那两份判断，可以脱离网关单独调用。

**解决什么。** 宿主的调用路径常常带逐跳补救（压缩上下文、摘图、剥离思考内容），此时没法把整条调用交给网关；但「调用前查额度、调用后记账」这两条规则不该因此各写一份——两份实现迟早对不上，而 quota 对不上的表现是「额度被悄悄放开」。subject= 还给了「账记在租户头上、身份仍是用户」的部署一个口子：判定与结算用同一个键，scope 检查、审计与计量里的主体不受影响。

**不做什么。** 不合并成「一次调用同时结两个主体的账」（一个调用记给谁由宿主的调用点决定，SDK 不替它猜）；不做异步账本（协议必须同步，流式生成器的 finally 里不能 await）；不内置任何默认额度。

#### SDK 用法

```python
# runnable: 本片段自包含，test_docs_snippets.py 会真跑一遍
from apexpilot.agentkit.model import Usage
from apexpilot.gateway.model import (
    MemoryQuotaLedger,
    QuotaLimit,
    StaticQuotaPolicy,
    check_quota,
    grant_with,
    record_usage,
)
from apexpilot.kernel.policy import Principal

principal = Principal(subject_id="alice")
policy = StaticQuotaPolicy(grant_with(QuotaLimit("daily", 1000, window_seconds=86_400)))
ledger = MemoryQuotaLedger()

# 调用前：超了就抛 QuotaExceededError，此时 token 还没花出去
check_quota(policy, ledger, principal, now=0.0)

# 调用后：记这一跳的真实用量；账本协议是同步的，流式生成器的 finally 里也调得动
record_usage(policy, ledger, principal, Usage(input_tokens=12, output_tokens=8), now=0.0)

# 也可以用 subject= 把账记在租户头上，身份（scope/审计/计量）仍是用户
print(ledger.used("alice", policy.grant_for(principal).limits[0], 0.0))  # 20
```

#### HTTP 用法

```bash
# 没有独立 HTTP 端点：准入与结算跑在宿主的调用点里，面板演示的是网关内置的那一份
# （/model/quota）。验证方式见 tester.commands；行为由 sdk/tests/test_model_quota_standalone.py 钉住。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `policy` | `QuotaPolicy` | 是 | 额度策略；传 None 表示不受限（两个函数都会直接返回） |
| `ledger` | `QuotaLedger` | 是 | 用量账本（同步协议）；与网关共用同一个实例，面板才看得到同一份用量 |
| `principal` | `Principal` | 是 | 调用主体，决定 grant 与默认的账本键 |
| `usage` | `Usage` | 是 | 本次调用的真实用量（record_usage 用） |
| `now` | `float` | 是 | 判定与记账的时刻，决定窗口口径；显式传入是为了让测试不睡真实秒数 |
| `subject` | `string` | 否 | 账本键，缺省取 principal.subject_id；传租户 ID 即「账记租户、身份是用户」 |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `None` | `None` | 否 | 两个函数都不返回值；超额时抛 QuotaExceededError（带 limit_name 与 retry_after） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `QuotaExceededError` | 主体超配额（带 limit_name 与 retry_after；累计口径的 retry_after 为 None） | check_quota 时某一档已用量 ≥ 上限 |

相关：`model.quota`、`model.provider`、`model.explicit-chain`

<a id="modelreasoning"></a>

### 思考内容（reasoning_content）

- 标识：`model.reasoning`
- 状态：**可用**

**是什么。** 解析 SSE 里的 reasoning_content（思考 / 思维链），聚合后单独放进 Message.meta['reasoning_content']，不进正文；下一轮请求时由 OpenAI 兼容适配器原样写回 assistant 消息。

**解决什么。** DeepSeek、Qwen3 这类端点把思考内容和正文分成两个字段，两边都必须对，只做一半就是线上故障：混进正文等于把内部推理直接发给用户（还可能被当成答复去执行），不回传则严格实现的供应商直接 400——它要求 assistant 消息里的 reasoning_content 与上一轮一致。SDK 的立场是「内容属性放 meta，不放正文」，这样前端可以自由选择展示（折叠、流式动画）或丢弃，而正文始终只是正文。

**不做什么。** 不把思考内容计入 usage 估算（供应商自己报）；不缓存思考内容做上下文压缩；不做「思考摘要」；不保证所有供应商都有该字段（没有就是空 meta）。

#### SDK 用法

```python
# runnable: 本片段自包含，test_docs_snippets.py 会真跑一遍
from apexpilot.agentkit import Message

# 聚合后的回复：正文在 text，思考内容在 meta
reply = Message.assistant("7 天内可以全额退款。", meta={"reasoning_content": "先确认时间范围。"})
print(reply.text)
print(reply.meta["reasoning_content"])

# 回传：把这一条原样放进下一轮 messages，适配器会写回 reasoning_content
history = [Message.user("怎么退款"), reply]
print(len(history))
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/agent/model-reasoning -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{}'
# => {"text":"7 天内可以全额退款。","reasoning":"用户问的是退款，先确认时间范围。",
#     "text_contains_reasoning":false,"reasoning_echoed":true}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `delta_reasoning` | `string` | 否 | 模型分片里的思考增量（由适配器解析，不是调用方传的）<br>例：`"先确认时间范围。"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `text` | `string` | 否 | 对话正文，不含思考内容 |
| `meta.reasoning_content` | `string` | 否 | 聚合后的思考内容；没有则 meta 为空 |
| `reasoning_echoed` | `boolean` | 否 | 下一轮请求体里是否带回了同样的 reasoning_content |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `ModelError` | 供应商在缺少 reasoning_content 时返回 400 | 手工构造 assistant 消息却丢掉了 meta 里的思考内容 |

相关：`model.stream`、`model.sse`、`model.openai-compat`

<a id="modelrequest-passthrough"></a>

### 供应商私有参数透传

- 标识：`model.request-passthrough`
- 状态：**可用**

**是什么。** 非保留的 options 原样写进请求体（enable_thinking / thinking_budget / search_options 这类各家私有的开关），保留键（model / messages / stream / stream_options / tools）由适配器保证不被覆盖，值为 None 的项直接不写。

**解决什么。** 私有参数没法在 SDK 里枚举——各家的名字和含义都不同，硬编码等于把 SDK 绑死在某几家的当前版本上，加一个参数就要发一次版。但保留键的形状必须由适配器守：让宿主覆盖 model 会导致计量归属错乱，覆盖 stream 会让流式解析器收到一次性响应，覆盖 stream_options 会丢掉 usage。None 的处理也是坑：有些供应商把显式 null 当成「把这个参数清空」，与「不传」不等价。

**不做什么。** 不校验未知参数的类型与取值范围（那是供应商的事，报错信息原样上抛）；不做参数名映射（不把 enable_thinking 翻译成别家的名字）；不保证私有参数在所有供应商上都生效；不把 None 当作「显式传 null」。

#### SDK 用法

```python
# runnable: 本片段自包含，test_docs_snippets.py 会真跑一遍
from typing import Any, Mapping

from apexpilot.agentkit import Message
from apexpilot.providers import OpenAICompatibleProvider

seen: dict[str, Any] = {}


def transport(body: Mapping[str, Any]):
    seen.update(dict(body))
    yield 'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
    yield "data: [DONE]\n\n"


provider = OpenAICompatibleProvider(api_key="sk-x", model="demo", transport=transport)
# 私有参数原样透传；model / stream 是保留键，改了也不生效；None 不写进请求体
import asyncio

asyncio.run(provider.ainvoke(
    [Message.user("hi")],
    temperature=0.3,
    enable_thinking=True,
    thinking_budget=2048,
    model="hacked",
    cache=None,
))
print(sorted(seen))
# ['enable_thinking', 'messages', 'model', 'stream', 'stream_options', 'temperature', 'thinking_budget']
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/agent/model-passthrough -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{}'
# => {"passthrough":{"enable_thinking":true,"thinking_budget":2048,...},
#     "reserved_untouched":{"model":"demo-model","stream":true},"none_dropped":true}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `options` | `object` | 否 | 任意关键字参数，非保留键原样进请求体，None 值被丢弃<br>例：`"{\"enable_thinking\": true, \"thinking_budget\": 2048}"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `payload_keys` | `array` | 否 | 实际写进请求体的顶层键 |
| `reserved_untouched` | `object` | 否 | 保留键的实际取值，证明没被宿主覆盖 |
| `none_dropped` | `boolean` | 否 | 值为 None 的参数是否没有出现在请求体里 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `ModelError` | 供应商对未知参数报 400 | 传了对面不认的私有参数 |

相关：`model.openai-compat`、`model.reasoning`、`model.name-normalization`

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

**是什么。** 内置一份只用标准库的 `ModelProvider` 实现，认的是 **Anthropic Messages 协议**（`POST /v1/messages`、`x-api-key` 头、SSE 命名事件、`tool_use` / `tool_result` content block）。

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

**是什么。** 内置一份只用标准库的 `ModelProvider` 实现，认的是 **OpenAI 兼容协议**（`POST {base_url}/chat/completions`、SSE 分帧、tool_calls 按 index 分片累积、`stream_options.include_usage`）。DeepSeek / 通义 / 月之暗面 / vLLM / Ollama / one-api 对外都是这套，一份实现覆盖一片。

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
