# 04 接真模型

## 本章目标

把第 2 章的假模型换成真供应商，并且**从第一次真实调用起就走网关**——不是「先跑通再补
治理」。理由很直接：配额不生效时返回值完全正常，只有账本不涨，等上线对账才发现已经超了
一个月的量。

**本章结束你有**：真实回答 + 按身份的路由 + 配额拦截，且换供应商不改业务代码。

---

## 4.1 换供应商：两个内置适配器

```python
# opspilot/providers.py —— 在第 2 章的基础上加这一段
import os

from apexpilot.providers import AnthropicProvider, OpenAICompatibleProvider


def build_real_provider():
    """按环境变量选协议，换厂商只改这三个参数。"""
    return OpenAICompatibleProvider(
        api_key=os.environ["DEEPSEEK_API_KEY"],
        model="deepseek-chat",
        base_url="https://api.deepseek.com",
        vendor="deepseek",                    # → model_id: deepseek:deepseek-chat
    )


def build_anthropic_provider():
    """协议不一样就换适配器，Agent 那侧一行不用改。"""
    return AnthropicProvider(
        api_key=os.environ["ANTHROPIC_API_KEY"],
        model="claude-3-5-sonnet-latest",
        max_tokens=4096,                      # 这个协议必填
    )
```

两个适配器的分工是**协议**，不是厂商：

| 适配器 | 认的协议 | 覆盖谁 |
|---|---|---|
| `OpenAICompatibleProvider` | `POST {base_url}/chat/completions` + SSE 分帧 | DeepSeek、通义、月之暗面、vLLM、Ollama、one-api… |
| `AnthropicProvider` | `POST /v1/messages` + 命名事件 SSE | Anthropic / 兼容 Messages 协议的网关 |

所以「换供应商」通常只是改 `base_url` 和 `model`；只有当对方协议都不一样时才换适配器。
两者都是零依赖实现，不重试、不猜多模态。

### 在测试台上把自己的模型接进来

上面是代码里的接法。如果你在用 `workbench`（功能试验台），不用改代码：
「使用方案」页顶部有一条模型配置栏，填 `base_url` / `model` / `api_key` 下发一次，
之后该页所有方案的 `/agent/run` 都走你的模型；不填则走 demo 的脚本 provider（回显）。

```bash
# 等价于代码里的那次构造：先装配、再存进 demo_server 的进程内存
curl -s -X POST localhost:8000/model/config \
  -H 'content-type: application/json' \
  -d '{"kind":"openai-compat","vendor":"deepseek","model":"deepseek-chat",
       "base_url":"https://api.deepseek.com","api_key":"sk-..."}'
# => {"configured":true,"provider":"real:deepseek:deepseek-chat","key_hint":"***xxxx",...}
```

响应里只回 `key_hint`（后四位）。这不是偷懒：完整 key 一旦回显，截图、日志、
复制粘贴都会多出一份副本。配置也只存进程内存，**重启 demo_server 就回到脚本 provider**。

本地模型同理，把 `base_url` 指向它就行（Ollama 默认 `http://localhost:11434/v1`，
本地服务不校验 key，但适配器要求非空，随手给一个）：

```python
from apexpilot.providers import OpenAICompatibleProvider

provider = OpenAICompatibleProvider(
    api_key="ollama",
    model="qwen2.5",
    base_url="http://localhost:11434/v1",
    vendor="ollama",
)
```

> 安全边界：浏览器里那份 key 只存本机 localStorage、只发给 localhost 的 demo_server。
> 这不是生产做法 —— 生产该由服务端持有凭证，浏览器永远看不到 key。
> 把 demo_server 暴露到公网，等于把这个配置端点交给所有人。

## 4.2 为什么不直接用 provider 给 Agent

`Agent(model=provider)` 能跑，但会**静默丢掉三件事**：

- **谁在问**：没有身份，配额和账目无从归属；
- **能不能问**：没有 scope 检查，任何能调到这段代码的人都能烧你的额度；
- **能问多少**：没有配额，一个循环 bug 能烧掉一整天。

而且这三件事失效时**返回值完全正常**——测试全绿，只有银行卡会告诉你。

## 4.3 装配网关：一行绑定

```python
# opspilot/providers.py —— 网关装配
from apexpilot.gateway.model import (
    ModelGateway, ModelRoute, QuotaGrant, QuotaLimit, StaticQuotaPolicy,
)


def build_gateway() -> ModelGateway:
    return ModelGateway(
        [
            ModelRoute("smart", build_real_provider(), requires_scope="model:invoke"),
            ModelRoute("cheap", build_cheap_provider(), requires_scope="model:invoke"),
            ModelRoute("deep", build_anthropic_provider(), requires_scope="model:invoke"),
        ],
        quota_policy=StaticQuotaPolicy(
            QuotaGrant(
                limits=(
                    # 滑动窗口：每小时最多 20 万 token
                    QuotaLimit(name="hourly", tokens=200_000, window_seconds=3600),
                    # 累计额度：永不重置（套餐总量）
                    QuotaLimit(name="plan", tokens=5_000_000),
                )
            )
        ),
    )
```

三个要点：

- **路由名对调用方可见，供应商不可见**。今天 `smart` 背后是 DeepSeek，明天换成本地模型，
  调用方代码不用动；
- **路由名重复会在构造时直接 `ValueError`**，不会静默覆盖。静默覆盖会让「路由指向谁」
  取决于装配顺序，排查时只能靠猜；
- **给了 `quota_policy` 却没给 `ledger` 时会自动建内存账本**。这是有意的：否则配额策略
  静默失效，运维配了限额、线上不生效、还没有任何报错。

`window_seconds=None` 是**累计**，正数是**滑动窗口**。同一主体多条限额，任一条超了都拒。

## 4.4 用起来：每请求一个 principal

```python
# opspilot/agents/triage.py
from apexpilot.kernel.policy import Principal


async def handle(question: str, principal: Principal, model_name: str = "smart") -> str:
    gateway = build_gateway()          # 生产上放模块级，这里为示例简洁
    agent = Agent(
        name="triage",
        instructions="你是运维助手。",
        model=gateway.provider_for(principal, model_name),   # ← 关键
        tools=(check_service,),
        limits=AgentLimits(max_steps=6),
    )
    result = await agent.run([Message.user(question)])
    return result.message.text
```

`provider_for` 只做一件事：把 `(principal, 路由名)` 绑成一个 `ModelProvider` 形状的视图。
此后每一轮模型调用都经过**准入**（路由 → scope → 配额）与**结算**（账本 + 计量），
`result.usage` 和账本记的是同一份。

⚠️ **别在启动时绑一次就复用**：那等于把所有用户记到同一个身份上，配额形同虚设。
`provider_for` 故意不缓存——它的缓存键是 principal，而主体数量没有上界。对象本身只有四个
字段，每请求造一个比管理生命期便宜。

`principal` 从哪来：

| 场景 | 怎么拿 |
|---|---|
| HTTP 请求 | `request.principal`，认证层已填好（第 6 章） |
| CLI / 定时任务 / 测试 | 自己造：`Principal(subject_id="alice", scopes=frozenset({"model:invoke"}))` |

SDK 里**没有**「当前用户」这种全局状态——这是刻意的，进程级全局身份在多租户下必然串。

## 4.5 验证：超额真的会被拦

```python
import asyncio

from apexpilot.agentkit import Agent
from apexpilot.agentkit.message import Message
from apexpilot.gateway.model import (
    ModelGateway, ModelRoute, ModelScopeForbiddenError, QuotaExceededError,
    QuotaGrant, QuotaLimit, StaticQuotaPolicy,
)
from apexpilot.kernel.policy import Principal

from opspilot.providers import CostedProvider     # 每次返回 100 tokens 用量的假 provider


async def main() -> None:
    gateway = ModelGateway(
        [ModelRoute("smart", CostedProvider(), requires_scope="model:invoke")],
        quota_policy=StaticQuotaPolicy(
            QuotaGrant(limits=(QuotaLimit(name="plan", tokens=200),))
        ),
    )
    alice = Principal(subject_id="alice", scopes=frozenset({"model:invoke"}))

    for i in range(1, 4):
        agent = Agent(name="t", instructions="x", model=gateway.provider_for(alice, "smart"))
        try:
            result = await agent.run([Message.user("ping")])
            print(f"第 {i} 次： ok，本次 {result.usage.total_tokens} tokens")
        except QuotaExceededError as exc:
            print(f"第 {i} 次： 被拦 —— {exc}")

    # scope 不够也不会放过
    bob = Principal(subject_id="bob", scopes=frozenset())      # 没有 model:invoke
    agent = Agent(name="t", instructions="x", model=gateway.provider_for(bob, "smart"))
    try:
        await agent.run([Message.user("ping")])
    except ModelScopeForbiddenError as exc:
        print("bob 被拦 ——", exc)


asyncio.run(main())
```

预期：

```
第 1 次： ok，本次 100 tokens
第 2 次： ok，本次 100 tokens
第 3 次： 被拦 —— quota_exceeded: 主体 'alice' 超出配额 'plan'：已用 200 / 上限 200 token
bob 被拦 —— forbidden: 主体 'bob' 缺少所需 scope 'model:invoke'
```

错误文案本身就是给人看的：配额超了会报**已用多少 / 上限多少**，scope 不足会报**缺哪个**。
路由名写错也同理：`model_not_found: 未知模型路由 'nope'；可用：smart` —— 把可用路由列出来，
不用去翻代码。

两条异常都不是 `ModelError`，所以**不会被 ReAct 当成「工具失败」自我纠正着继续烧额度**
——这是刻意的设计，第 2 章那条「工具失败不抛异常」的规则在这里正好相反。

## 4.6 现在你的项目能做什么

```bash
./.venv/bin/python -m opspilot.agents.triage      # 换真 key 后就是真实回答
```

- 真实回答，且换供应商只改三个参数；
- 每次调用都带身份，scope 不足直接拒；
- 配额有两档（滑动窗口 + 累计），超了拦截而不是静默放行；
- `result.usage` 与账本是同一份数据（第 14 章把它变成账单）。

> 🧪 **可以点着看**：`cd workbench && npm run dev` → 「使用方案」→ **⑩ 模型层：调用、流式、配额**

## 下一章

现在这些东西都活在进程里——`python -m opspilot.agents.triage` 跑完就没了，客户调不到。
下一章把它变成 HTTP 服务：路由、统一响应、中间件链、幂等，以及「一个 handler 里怎么拿到
principal」。
👉 [05 变成服务](05-service.md)
