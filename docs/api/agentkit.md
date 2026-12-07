<!-- 本文件由 workbench/scripts/gen-docs.mjs 从 workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# agentkit

共 6 项：可用 6。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [单 Agent 运行](#agentkitagent-run) | 可用 | 给定角色设定、模型与工具集，跑一轮 ReAct 循环：问模型 → 执行工具 → 回填结果 → 再问，直到模型给出不含工具调用的答复，或撞上 `max_steps` 预算。轨迹里每一步都可观察（`model_start` / `tool_call` / `tool_result` / `text_delta` / `step_end` / `final`）。 |
| [上下文压缩（失败降级）](#agentkitcompress) | 可用 | 历史超过阈值时，把最早的一段对话压成**一条摘要**再发给模型；最近几条保留原文。摘要失败（超时 / 供应商 500 / 返回空）一律降级为截断，调用方永远拿到一个可用的历史。 |
| [检索式注入（按 query 捞原话）](#agentkitrecall) | 可用 | 从早期历史里按 query 捞出最相关的几条**原话**，拼成一条可插入的消息（带「【相关历史片段】」前缀）。默认用字符 bigram 覆盖率打分，零依赖；要向量相似度就注入自己的 `scorer`。 |
| [执行重放（模型响应 tape）](#agentkitreplay) | 可用 | 把一次模型调用的完整响应录成 tape（单文件 JSON，按请求内容哈希索引），之后用**同一份请求**放回来，逐 chunk 一致。`record` 打真实模型并落盘，`replay` 的 provider 是 `None`——回放这条路径上没有任何供应商可打，所以 CI 里不需要 API key。 |
| [工具调用序列对比（执行重放的 A 层）](#agentkitreplay-sequence) | 可用 | 同输入跑两遍，比**模型的工具调用序列**——还是不是按原来的顺序调同样的工具、传同样的参数。基准可以从 tape 里直接读（`tool_sequence_from_chunks`），也可以来自上一次真实执行（`tool_sequence` 读 `AgentEvent` 流）。结论给一个布尔，证据给「首个分歧在第几位、哪种形态、参数路径从什么变成了什么」。 |
| [工具定义与参数校验](#agentkittool-schema) | 可用 | 用 @tool 装饰器把 Python 函数变成工具，自动生成 JSON Schema 并按 Schema 校验模型传来的参数。 |

---

<a id="agentkitagent-run"></a>

### 单 Agent 运行

- 标识：`agentkit.agent-run`
- 状态：**可用**

**是什么。** 给定角色设定、模型与工具集，跑一轮 ReAct 循环：问模型 → 执行工具 → 回填结果 → 再问，直到模型给出不含工具调用的答复，或撞上 `max_steps` 预算。轨迹里每一步都可观察（`model_start` / `tool_call` / `tool_result` / `text_delta` / `step_end` / `final`）。

**解决什么。** 「模型与工具怎么交替」这段编排是所有 agent 的共同骨架，业务只该声明 agent 是什么，不该每处手写一遍循环。更关键的是把**预算**做成显式参数：没有 `max_steps`，模型一旦反复调同一个工具就会无限烧钱，而且表现是「请求卡住」——最坏的一类故障，既没报错也没结果。让超预算抛错（而不是静默返回半截轨迹），调用方才能区分「跑完了」和「被我掐断了」。

**不做什么。** 不做图调度与并发分支（那是执行器/编排的活）；不做挂起恢复与状态持久化（检查点属于会话与审批的边界，不是单次 run）；不做重试策略（模型失败重试是适配器的事）；不内置任何具体供应商（`ModelProvider` 由宿主实现）—— 内置的只有**协议适配器** `providers.OpenAICompatibleProvider`，它只认 `POST /chat/completions` 这套协议，端点、模型、凭证、计量归属全由宿主给；接非兼容协议的厂商仍需宿主自己实现 `ModelProvider`。

#### SDK 用法

```python
import asyncio

from apexpilot.agentkit import Agent, AgentLimits, Message
from apexpilot.agentkit.message import Role, ToolCall
from apexpilot.agentkit.model import BaseModelProvider, ModelCapabilities, ModelChunk, Usage
from apexpilot.agentkit.tool import tool


@tool(id="demo.clock")
def clock() -> str:
    """返回当前 UTC 时间。"""
    return "2026-01-01T08:00:00+00:00"


class OneToolProvider(BaseModelProvider):
    """第一轮发起工具调用，第二轮据结果作答。"""

    @property
    def model_id(self) -> str:
        return "demo/one-tool"

    @property
    def capabilities(self) -> ModelCapabilities:
        # 基类默认「不支持工具」，不覆写这行会在传 tools 时被能力校验拒掉
        return ModelCapabilities(supports_tools=True)

    async def _astream(self, messages, *, tools=(), **options):
        # 用「历史里有没有 role=tool」判断第几轮：计数器会在并发时串台
        tool_message = next((m for m in reversed(messages) if m.role is Role.TOOL), None)
        if tool_message is None:
            yield ModelChunk(
                delta_tool_calls=(
                    ToolCall(id="c1", name="demo.clock", arguments={}),
                ),
                finish_reason="tool_calls",
            )
            return
        yield ModelChunk(delta_text=f"现在是 {tool_message.text}")
        yield ModelChunk(usage=Usage(input_tokens=10, output_tokens=8), finish_reason="stop")


agent = Agent(
    name="clock-agent",
    instructions="先用 demo.clock 查时间，再回答。",
    model=OneToolProvider(),
    tools=(clock,),
    limits=AgentLimits(max_steps=4),
)

result = asyncio.run(agent.run([Message.user("现在几点？")]))
print(result.steps)               # 2：一轮调工具，一轮作答
print(result.message.text)        # 现在是 2026-01-01T08:00:00+00:00
print(len(result.tool_results))   # 1
print(result.usage.total_tokens)  # 各轮累加

# 预算掐断是异常，不是「返回半截」：调用方必须能区分这两种结果。
# 预算属于构造期属性，临时改要用 replace，别去改共享实例
from dataclasses import replace

from apexpilot.agentkit import AgentBudgetExceededError

tight = replace(agent, limits=AgentLimits(max_steps=1))
try:
    asyncio.run(tight.run([Message.user("现在几点？")]))
except AgentBudgetExceededError as exc:
    print("超预算：", exc)

# ---- 真机验收记录 ----
# 上面的 OneToolProvider 是假的：它只能证明「我们设计的协议形态自洽」，证明不了
# 「真模型的形态我们认得」。真模型的关键差异是 tool_calls **分片到达**——同一 index
# 的 arguments 逐字符 push，必须在适配层按 index 累积后一次性产出完整 ToolCall。
#
# sdk/examples/providers/deepseek.py 是最小可用的真实适配器（标准库 urllib，
# 零额外依赖，线程 + asyncio.Queue 桥接流式）；sdk/examples/verify_agent_run.py
# 用它跑完整 ReAct（模型必须调两个工具、拿到结果、再给结论）：
#   export DEEPSEEK_API_KEY=sk-...
#   python -m examples.verify_agent_run
# 2026-12-05 实测 deepseek-flash：steps=2、工具轨迹 clock → lookup:deploy、
# 1.3~2.0s，连跑 4 次行为一致，答案里的时间戳与工具返回值吻合（不是编的）。
# 这两个文件**不属于 SDK**（见 notDoing：不内置供应商），只作为宿主参考。
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m examples.demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# ① 一次完整循环：模型发起工具调用 → Agent 执行 → 结果回灌 → 最终答复
curl -s -X POST localhost:8000/agent/run -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"text":"现在几点？"}'
# => {"steps":2,
#     "tools":[{"call_id":"call-demo-1","ok":true,"value":"2026-12-05T12:32:45+00:00"}],
#     "events":[{"type":"model_start","step":1},{"type":"tool_call","step":1},
#               {"type":"tool_result","step":1},{"type":"step_end","step":1},
#               {"type":"model_start","step":2},…,{"type":"final","step":2}],
#     "text":"[demo/agent] 工具返回：2026-…","usage":{"total":…}}

# ② 预算故意调小：必须报 AGENT_BUDGET_EXCEEDED，而不是返回半截轨迹
curl -s -X POST localhost:8000/agent/run -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"text":"现在几点？","max_steps":1}'
# => 400 {"error":{"code":"AGENT_BUDGET_EXCEEDED","message":"agent 'demo-agent' 在 1 轮内未收敛…"}}

# ③ 空输入：是「你传错了」，也是 400
curl -s -X POST localhost:8000/agent/run -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"text":"   "}'
# => 400 {"error":{"code":"bad_request","message":"text 不能为空…"}}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `text` | `string` | 是 | 发给 agent 的一句话。demo 的模型会据此发起一次 demo.clock 调用<br>例：`"现在几点？"` |
| `max_steps` | `integer` | 否 | 最多几轮，不填用服务端默认（4）。填 1 能稳定看到「超预算」这条路径<br>例：`"1"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `text` | `string` | 否 | 最终 assistant 答复（模型拿到工具结果后生成） |
| `steps` | `integer` | 否 | 实际用了几轮。走完一次工具调用至少 2 轮 |
| `tools` | `array<object>` | 否 | 每次工具调用的结果。ok=false 是**正常业务结果**，不是异常——工具失败由模型决定要不要换路 |
| `events` | `array<object>` | 否 | 完整轨迹。按 step 分组，每轮以 model_start 开头、step_end 收尾，最后一轮以 final 结束 |
| `usage` | `object` | 否 | 各轮 token 累加（input / output / total） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `AGENT_BUDGET_EXCEEDED` | 超出 max_steps 仍未收敛 | max_steps 填 1 后点运行 |
| `AGENT_INPUT_INVALID` | 输入非法（空消息 / 自带 system 消息） | 需要直接调 SDK；demo 端点会先挡住空 text 并返回 bad_request |
| `HTTP_403` | 没有 chat scope | 换成不带 chat scope 的 token 后点运行 |

相关：`agentkit.tool-schema`、`agentkit.compress`、`modules.chat`

<a id="agentkitcompress"></a>

### 上下文压缩（失败降级）

- 标识：`agentkit.compress`
- 状态：**可用**

**是什么。** 历史超过阈值时，把最早的一段对话压成**一条摘要**再发给模型；最近几条保留原文。摘要失败（超时 / 供应商 500 / 返回空）一律降级为截断，调用方永远拿到一个可用的历史。

**解决什么。** 只做硬截断的代价不报错——早期说过的约束被悄悄丢掉，表现成「模型突然不遵守一开始的要求」。这类故障最难查：对话看起来完全正常。而压缩本身要多一次模型调用，所以它必须**可关、可降级、不改调用方数据**，否则等于用一个新失败点换掉一个旧问题。

**不做什么。** 不做检索式注入（按 query 捞相关**原话**是另一件事，见 `agentkit.recall`）；不改调用方的 `history`（摘要不可逆，同一份历史可能被重试/换模型各用一遍）；不把摘要写成 system 消息（很多中转只允许第一条是 system，中途插会被静默丢弃——那比报错更糟）。

#### SDK 用法

```python
import asyncio

from apexpilot.agentkit import BaseModelProvider, Message, ModelChunk
from apexpilot.agentkit.compress import compress_history


class StubSummary(BaseModelProvider):
    """演示用摘要供应商。真实项目里换成你的模型适配器。"""

    @property
    def model_id(self) -> str:
        return "demo/summarizer"

    async def _astream(self, messages, *, tools=(), **options):
        yield ModelChunk(delta_text="用户要求按方案 A 推进，审计日志保留。", finish_reason="stop")


history = []
for i in range(1, 9):
    history.append(Message.user(f"第 {i} 轮：继续按方案 A，审计日志必须保留。"))
    history.append(Message.assistant(f"已处理第 {i} 轮。"))

result = asyncio.run(
    compress_history(
        history,
        model=StubSummary(),
        threshold=6,      # 超过 6 条才压
        keep_recent=2,    # 最近 2 条保留原文
        timeout=1.0,      # 摘要调用超时即降级
    )
)

print(len(history), len(result.messages), result.summarized)
# 16 3 14 —— 14 条压成 1 条摘要，最近 2 条原文保留
print(result.messages[0].text.split("\n")[0], result.used_model)
# 【早期对话摘要】 True
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/agent/compress -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"turns":8,"threshold":6,"keep_recent":2}'
# => {"before":16,"after":3,"summarized":14,"used_model":true,"cached":false,
#     "model_calls":1,"note":"","summary":"【早期对话摘要】\n用户先后提出 7 条要求；…"}

# 再点一次（同样的输入）：命中缓存，不再调模型
# => {..., "used_model":false, "cached":true, "model_calls":0}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `turns` | `integer` | 否 | 造几轮对话（每轮 user + assistant 两条），默认 8<br>例：`8` |
| `threshold` | `integer` | 否 | 超过这么多条才压，默认 6<br>例：`6` |
| `keep_recent` | `integer` | 否 | 最近多少条保留原文，必须小于 threshold，默认 2<br>例：`2` |
| `fail` | `boolean` | 否 | 勾选后让摘要供应商抛错，用来看「降级到截断」。勾选时**不走缓存**，否则先成功一次就会命中缓存、永远看不到降级<br>例：`false` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `before` | `integer` | 否 | 压缩前的消息条数 |
| `after` | `integer` | 否 | 压缩后的消息条数（含那 1 条摘要） |
| `summarized` | `integer` | 否 | 被压成摘要的原始消息条数；降级时为 0 |
| `used_model` | `boolean` | 否 | 这次是否真的调了模型（缓存命中时为 false） |
| `cached` | `boolean` | 否 | 是否命中摘要缓存 |
| `model_calls` | `integer` | 否 | 本次新增的模型调用次数 |
| `summary` | `string` | 否 | 摘要正文，带「【早期对话摘要】」前缀；降级时为 null |
| `note` | `string` | 否 | 为什么没压 / 为什么降级（面板上最该看的一栏） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_401` | 未携带凭证 | 清掉试验台登录态后点击运行 |
| `HTTP_400` | keep_recent 不小于 threshold（那样永远不会触发压缩） | 把 threshold 填成 2、keep_recent 填成 2 |

相关：`agentkit.agent-run`、`agentkit.recall`

<a id="agentkitrecall"></a>

### 检索式注入（按 query 捞原话）

- 标识：`agentkit.recall`
- 状态：**可用**

**是什么。** 从早期历史里按 query 捞出最相关的几条**原话**，拼成一条可插入的消息（带「【相关历史片段】」前缀）。默认用字符 bigram 覆盖率打分，零依赖；要向量相似度就注入自己的 `scorer`。

**解决什么。** 压缩解决「放不下」，注入解决「压掉了但还想要」。摘要留结论、丢原话，而后续问题常常正好要某一句原话（「你上次说的保留策略具体是什么」）。只做压缩的话，模型只看到「用户提过保留策略」，却看不到「保留 90 天」——而那个数字恰好就是被追问的东西。另一个容易忽略的点是**别重复注入**：最近几条本来就在上下文里，再捞一遍只是白烧 token。

**不做什么。** 不内置向量库或远程 embedding（历史是几十条的量级，线性打分足够；为此拉基建会把「可嵌入」变成「必须带基建」——要向量就注入 `scorer`）；不检索最近窗口内的消息（那是重复 token）；不截断超出预算的片段（半句话比没有更糟，模型会把它当完整事实读）；不改调用方的 `history`，也不替调用方决定插在哪儿。

#### SDK 用法

```python
from apexpilot.agentkit import Message, recall_relevant

history = [
    Message.user("合规要求：审计日志保留 90 天，不能短。"),
    Message.assistant("已记录：审计日志保留 90 天。"),
    Message.user("性能目标：压测跑满 200 并发。"),
    Message.user("刚才说的日志要求是什么来着？"),   # 最近一条，不参与检索
]

result = recall_relevant(
    history,
    "审计日志要保留多久",
    top_k=3,          # 最多注入几条
    min_score=0.2,    # 低于这个分不注入（没命中是正常结果）
    max_chars=600,    # 预算；放不下的整条跳过，不截断
    keep_recent=1,    # 最近 1 条视为已在窗口内，不重复注入
)

print(result.message.text if result.message else None)
# 【相关历史片段】
# 以下是更早对话里与当前问题相关的原话（不是摘要）：
# - [user] 合规要求：审计日志保留 90 天，不能短。
# - [assistant] 已记录：审计日志保留 90 天。
print(result.hits[0].index, round(result.hits[0].score, 2))   # 0 0.71

# 用法就是「拿到 message 自己插」——通常插在摘要之后、最近消息之前：
# messages = [*messages[:1], result.message, *messages[1:]] if result.message else messages

# 要向量相似度：注入自己的打分器（返回 0..1），SDK 不因此背上基建依赖
# result = recall_relevant(history, query, scorer=my_embedding_scorer)
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# demo 的历史是编好的 6 轮（每轮内容不同），所以「挑得准」看得出来
curl -s -X POST localhost:8000/agent/recall -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"query":"审计日志保留多久"}'
# => {"query":"审计日志保留多久","injected":2,"scanned":10,
#     "hits":[{"index":2,"role":"user","score":0.714,"text":"合规要求：审计日志保留 90 天，不能短。"},
#             {"index":3,"role":"assistant","score":0.714,"text":"已记录：审计日志保留 90 天。"}],
#     "message":"【相关历史片段】\n以下是更早对话里…","note":"命中 2 条 / 扫描 10 条（最近 2 条不参与）"}

# 换个 query：命中的是**另一条**（这才叫检索，不是「取最近 N 条」）
curl -s -X POST localhost:8000/agent/recall -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"query":"压测的并发目标是多少"}'
# => {"injected":1,"hits":[{"index":4,...,"text":"性能目标：压测跑满 200 并发，P99 小于 800ms。"}],...}

# 无关的 query：不注入（injected=0，message=null）——这是正常结果，不是错误
curl -s -X POST localhost:8000/agent/recall -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"query":"今天晚上吃什么"}'
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `query` | `string` | 是 | 当前问题。空值直接拒绝——空 query 去检索只会捞回一堆噪声<br>例：`"审计日志保留多久"` |
| `turns` | `integer` | 否 | demo 用几轮历史（每轮 user + assistant，默认 6 轮 = 12 条）<br>例：`6` |
| `top_k` | `integer` | 否 | 最多注入几条（默认 3）<br>例：`3` |
| `min_score` | `number` | 否 | 相关度阈值 0..1（默认 0.2）。调高到 0.9 可以看到「一条都不注入」<br>例：`0.2` |
| `keep_recent` | `integer` | 否 | 最近这么多条视为已在窗口内，不参与检索（默认 2）<br>例：`2` |
| `max_chars` | `integer` | 否 | 注入内容的字符预算（默认 600）。调小能看到「超预算整条跳过」<br>例：`600` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `scanned` | `integer` | 否 | 参与打分的条数（历史总数减去最近窗口） |
| `injected` | `integer` | 否 | 实际注入的条数。为 0 表示没命中或不值得注入 |
| `message` | `string` | 否 | 拼好的注入消息（带「【相关历史片段】」前缀）；没命中时为 null |
| `hits` | `array<object>` | 否 | 命中的片段，含 index（原始历史下标）、role、score、text |
| `note` | `string` | 否 | 为什么没注入 / 命中了多少——降级时也写在这里 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_400` | query 为空 / min_score 不在 0..1 / top_k 等参数越界 | 把 query 留空后运行 |
| `HTTP_401` | 未携带凭证 | 清掉试验台登录态后运行 |

相关：`agentkit.compress`

<a id="agentkitreplay"></a>

### 执行重放（模型响应 tape）

- 标识：`agentkit.replay`
- 状态：**可用**

**是什么。** 把一次模型调用的完整响应录成 tape（单文件 JSON，按请求内容哈希索引），之后用**同一份请求**放回来，逐 chunk 一致。`record` 打真实模型并落盘，`replay` 的 provider 是 `None`——回放这条路径上没有任何供应商可打，所以 CI 里不需要 API key。

**解决什么。** 模型输出本身不可复现（温度、版本、供应商漂移），所以「重放执行」必须先有**确定性**，再有「对比」。没有 tape 时，依赖模型的测试只有两个结局：要么联网（慢、要 key、偶尔闪红），要么把断言放宽到「有没有返回文本」——那等于什么都没验。tape 把「同输入同结果」变成可执行的约束，后面「工具调用序列对比」才有意义（否则每次工具序列都可能不同，只能比结构比不了内容）。

**不做什么。** 不按调用序号回放（少调一次、多调一次就全错；内容哈希天然满足「同输入同结果」，改提示词后旧 tape 会自动 miss 而不是误命中）；不在 replay 模式静默降级去打真实模型（那样「确定性测试」会变成偶尔联网、偶尔结果不同却仍然绿的测试，比没有 tape 更糟）；不录工具结果（工具副作用属于「工具序列对比」那一层，混进来就分不清是模型变了还是工具变了）；不在中途 `break` 时写 tape（半截响应回放出去，症状是「模型总是只说半句」）；不做自动脱敏——tape 里是完整 messages 与模型输出，可能含用户数据，该由录的人负责，自动脱敏漏一处就是数据泄露。

#### SDK 用法

```python
import asyncio

from apexpilot.agentkit import (
    BaseModelProvider,
    FileTapeStore,
    Message,
    ModelChunk,
    TapeMissError,
    TapeMode,
    TapeProvider,
)


class Echo(BaseModelProvider):
    """任何 BaseModelProvider 都能被 tape 包住；这里用回显代替真供应商。"""

    model_id = "demo/smart"

    async def _astream(self, messages, *, tools, **options):
        yield ModelChunk(delta_text=f"收到：{messages[-1].text}")


store = FileTapeStore("tapes/regression.json")

# ① 录：打一次真实 provider，完整消费后才写入
recorder = TapeProvider(Echo(), store, mode=TapeMode.RECORD, model_id="demo/smart")
reply = asyncio.run(recorder.ainvoke([Message.user("把发布顺序讲一遍")]))
print(recorder.stats())      # {'mode': 'record', ..., 'recorded': 1, 'partial': 0}

# ② 放：wrapped=None —— 这条路径上没有供应商可打，CI 里不需要 API key
player = TapeProvider(None, store, mode=TapeMode.REPLAY, model_id="demo/smart")
same = asyncio.run(player.ainvoke([Message.user("把发布顺序讲一遍")]))
assert same.message.text == reply.message.text
print(player.stats())        # {'mode': 'replay', 'hits': 1, 'misses': 0, ...}

# ③ 改一个字就 miss：直接报错，不会静默改打真实模型
try:
    asyncio.run(player.ainvoke([Message.user("把发布顺序讲两遍")]))
except TapeMissError as exc:
    print(exc)               # tape 未命中 key=... 修法：用 TapeMode.RECORD 重跑一次

# 开发期想「有则放、无则录」就换 AUTO：缓存命中时不碰网络
auto = TapeProvider(Echo(), store, mode=TapeMode.AUTO, model_id="demo/smart")
asyncio.run(auto.ainvoke([Message.user("一条没录过的请求")]))   # 录
asyncio.run(auto.ainvoke([Message.user("一条没录过的请求")]))   # 放
print(auto.stats()["hits"], auto.stats()["recorded"])            # 1 1
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# compare = 一次跑完三步：录 → 放 → 未命中，是面板默认动作
curl -s -X POST localhost:8000/agent/replay -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"message":"把发布顺序讲一遍","action":"compare"}'
# => {"action":"compare","model_id":"demo/tape",
#     "store":{"path":"/tmp/apexpilot-tape-xxx/demo-tape.json","schema_version":1,"tapes":1,...},
#     "steps":[{"action":"record","key":"3f2a…","chunks":3,"stats":{"recorded":1,...}},
#              {"action":"play","matches_tape":true,"stats":{"hits":1,"recorded":0,...}},
#              {"action":"miss","rejected":true,"code":"TAPE_MISS","error":"tape 未命中 key=…"}]}

# 只回放（不录）：tape 里没有这条就 400 + TAPE_MISS，绝不改成打真实模型
curl -s -X POST localhost:8000/agent/replay -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"message":"从没录过的请求","action":"play"}'
# => 400 {"error":{"code":"TAPE_MISS","message":"tape 未命中 key=… 修法：用 TapeMode.RECORD 重跑一次…"}}
# tape 完全为空时执行 play，会先被拦下来（不去构造一个没有供应商的 provider）：
# => 400 {"error":{"code":"bad_request","message":"tape 还是空的：先点一次 record…"}}

# 看落盘结果：是否按 key 排序、每条几个 chunk
curl -s localhost:8000/agent/replay/tapes -H "authorization: Bearer $TOKEN"
# => {"count":2,"sorted_by_key":true,"schema_version":1,
#     "tapes":[{"key":"…","model_id":"demo/tape","chunks":3,"text":"[demo/tape] 收到：…"}]}

# 注意：demo 的 tape 写临时目录（录制内容含明文，不该进仓库）。提交当回归基准时
# 自己指定 FileTapeStore 路径，并且**先脱敏再提交**。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `message` | `string` | 是 | 要发给模型的一句话。它就是 tape 主键的一部分——改一个字，回放就会 miss<br>例：`"把发布顺序讲一遍"` |
| `action` | `enum(record\|play\|miss\|compare\|tapes)` | 否 | record 只录 / play 只放 / miss 换一条没录过的请求检验报错 / compare 三步连跑（默认）/ tapes 只看已落盘的 tape<br>例：`"compare"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `steps` | `array<object>` | 否 | 按动作排列的执行记录。record 带 key 与 chunks；play 带 matches_tape（与 tape 文件逐字节一致）；miss 带 rejected 与 error |
| `store` | `object` | 否 | tape 文件的位置、schema 版本、条数与字节数——"真落盘了"的证据 |
| `model_id` | `string` | 否 | 参与哈希的模型标识。写成别的值会导致永远 miss，所以它必须显式出现在结果里 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_400` | message 为空 / action 不在五值内 / tape 为空时执行 play | 把 message 清空后点运行，或先不录直接点 play |
| `TAPE_MISS` | replay 模式没命中 tape：直接报错（400），不会静默改打真实模型 | action 选 miss（它故意用一条没录过的请求回放），或 action=play 时换一句没录过的话 |
| `HTTP_403` | 没有 chat scope | 换成不带 chat scope 的 token 后点运行 |

相关：`agentkit.compress`、`agentkit.recall`

<a id="agentkitreplay-sequence"></a>

### 工具调用序列对比（执行重放的 A 层）

- 标识：`agentkit.replay-sequence`
- 状态：**可用**

**是什么。** 同输入跑两遍，比**模型的工具调用序列**——还是不是按原来的顺序调同样的工具、传同样的参数。基准可以从 tape 里直接读（`tool_sequence_from_chunks`），也可以来自上一次真实执行（`tool_sequence` 读 `AgentEvent` 流）。结论给一个布尔，证据给「首个分歧在第几位、哪种形态、参数路径从什么变成了什么」。

**解决什么。** B 层的 tape 保证了「同输入同结果」，但它只回答「模型说了什么」。真正会静默坏掉的是**工具行为**：提示词改一句、工具描述改一行、换了模型版本，模型可能就不查直接写了。这类回归不会让测试报错——最终答复看起来仍然通顺，只是绕过了业务约束。没有序列对比时，只能靠人读日志，或者写一堆「断言这次调了 search」的脆弱测试；有了它，一次比较就能定位到第几个调用、哪个参数。

**不做什么。** 不比工具结果（结果由工具实现决定，改一行工具代码就会让 diff 全是噪音，真正「模型变了」反而看不见）；不按集合比较、不重排（先查后写与先写后查是完全不同的行为，做成集合比较会让最该抓的回归漏掉）；不做完整序列对齐（LCS / 编辑距离）——只做一步探测，探不出来就保守报 `name_changed`，因为完整对齐会把「少调一次」摊成两处细微差异，比「第 3 位期望 search 实际 write」难读得多；不比较模型文本（那是 B 层 tape 的事）；不做「通过/失败」的自动裁决——是否把分歧算回归由人判断，有时改提示词就是为了改序列；不做自动重录（否则回归基准会悄悄跟着实现走，最终永远绿）。

#### SDK 用法

```python
from apexpilot.agentkit import ToolStep, compare_sequences

# 基准：上次录制的工具调用序列（也可从 tape 直接读，见 agentkit.replay）
baseline = [
    ToolStep(name="search", arguments={"query": "保留策略"}),
    ToolStep(name="write", arguments={"path": "/tmp/retention"}),
]

# 实际：这次跑了一遍，收 AgentEvent 里 type == "tool_call" 的那些
actual = [
    ToolStep(name="search", arguments={"query": "保留策略"}),
    ToolStep(name="now", arguments={}),
    ToolStep(name="write", arguments={"path": "/tmp/retention"}),
]

report = compare_sequences(baseline, actual)
print(report.match)                                   # False
print(report.first_divergence.index)                  # 1
print(report.first_divergence.kind.value)             # extra —— 多调了一个 now

# 只看参数：路径直接指到出问题的那个字段，而不是「参数不同」
changed = compare_sequences(
    [ToolStep(name="search", arguments={"query": "保留策略"})],
    [ToolStep(name="search", arguments={"query": "保留多久"})],
)
print(changed.first_divergence.argument_diffs[0].path)   # arguments.query

# 真实执行路径：只有 tool_call 算调用，tool_result 不算
# from apexpilot.agentkit import tool_sequence
# events = [event async for event in agent.astream([Message.user("...")])]
# actual = tool_sequence(events)

# 拿 tape 当基准时，一条都用不上「重跑」：
# baseline = tool_sequence_from_chunks(store.get(key).chunks)
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# 中段多调一个：一步探测报 extra@1（不是「该调 write 调了 now」）
curl -s -X POST localhost:8000/agent/replay/sequence -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"scenario":"extra"}'
# => {"scenario":"extra","match":false,"base_len":2,"actual_len":3,
#     "first_divergence":{"index":1,"kind":"extra","expected":null,
#                         "actual":{"name":"now","arguments":{}},
#                         "argument_diffs":[],"truncated":false},
#     "base":[{"name":"search",...},{"name":"write",...}],
#     "actual":[{"name":"search",...},{"name":"now",...},{"name":"write",...}]}

# 四种分歧各一个场景，切换就能看到 diff 长什么样
for s in same missing rename arguments; do
  curl -s -X POST localhost:8000/agent/replay/sequence -H "authorization: Bearer $TOKEN" \
    -H 'content-type: application/json' -d "{\"scenario\":\"$s\"}" \
    | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d["scenario"], d["match"], (d["first_divergence"] or {}).get("kind"))'
done
# => same True None
#    missing False missing
#    rename False name_changed
#    arguments False arguments_changed
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `scenario` | `enum(same\|extra\|missing\|rename\|arguments)` | 是 | same 全一致 / extra 中段多调一个 / missing 中段少调一个 / rename 等长换工具 / arguments 工具没换参数变了<br>例：`"extra"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `match` | `boolean` | 否 | 两份序列是否一致。CI 用它做判定；false 时下面一定有 first_divergence |
| `first_divergence` | `object` | 否 | 首个分歧。含 index（第几次调用）、kind（四种形态）、expected / actual、argument_diffs（路径 + 期望 + 实际）、truncated |
| `base` | `array<object>` | 否 | 基准序列（name + arguments，不含 id） |
| `actual` | `array<object>` | 否 | 实际序列。与 base 并排看，能直接看出错位在哪 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_400` | scenario 不在五个取值内 | 把 scenario 改成 whatever 后点运行 |
| `HTTP_403` | 没有 chat scope | 换成不带 chat scope 的 token 后点运行 |

相关：`agentkit.replay`、`agentkit.compress`

<a id="agentkittool-schema"></a>

### 工具定义与参数校验

- 标识：`agentkit.tool-schema`
- 状态：**可用**

**是什么。** 用 @tool 装饰器把 Python 函数变成工具，自动生成 JSON Schema 并按 Schema 校验模型传来的参数。

**解决什么。** 模型给的参数不可信。Schema 生成错或校验放松，错误会一路跑到业务逻辑里才暴露，排查成本极高。

**不做什么。** 不支持嵌套 dataclass、多分支 Union、固定长度元组、dict 非 str 键、*args/**kwargs；不做隐式类型转换。

#### SDK 用法

```python
from apexpilot.agentkit import tool

@tool(id="module:demo.echo")
def echo(text: str, times: int = 1) -> list[str]:
    """原样回显。"""
    return [text] * times

print(echo.schema()["parameters"])
# {'type': 'object', 'properties': {...}, 'required': ['text'],
#  'additionalProperties': False}
```

#### HTTP 用法

```bash
# 工具本身无 HTTP 接口；经 gateway 暴露为函数调用接口，尚未实现。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `text` | `string` | 是 | 要回显的文本<br>例：`"hi"` |
| `times` | `integer` | 否 | 重复次数，默认 1<br>例：`2` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `parameters` | `object` | 否 | 生成的 JSON Schema（含 required 与 additionalProperties=false） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `UNSUPPORTED_TYPE` | 注解不在支持范围内 | 给参数标注自定义 dataclass |
| `TOOL_ARGUMENT_INVALID` | 实参不符合 Schema（含类型不符与未知参数） | 传 times="2"（字符串） |

相关：`agentkit.agent-run`
