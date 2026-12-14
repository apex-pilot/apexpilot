<!-- 本文件由 sdk/workbench/scripts/gen-docs.mjs 从 sdk/workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# agentkit

共 19 项：可用 19。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [单 Agent 运行](#agentkitagent-run) | 可用 | 给定角色设定、模型与工具集，跑一轮 ReAct 循环：问模型 → 执行工具 → 回填结果 → 再问，直到模型给出不含工具调用的答复，或撞上 `max_steps` 预算。轨迹里每一步都可观察（`model_start` / `tool_call` / `tool_result` / `text_delta` / `step_end` / `final`）。 |
| [人工审批与检查点中断恢复](#agentkitapproval) | 可用 | 执行到敏感节点时抛 NodeInterrupt 落下检查点与待审批记录；批准后带 fencing token 从检查点恢复，同一条审批第二次恢复必须被拒。响应里给出 side_effects.commit_executions（副作用实际执行次数）与 resume_again.rejected。 |
| [审批策略与多签（同步 / 异步服务）](#agentkitapproval-policy) | 可用 | ApprovalPolicy 描述「等谁、等几个、超时怎么办、驳回后去哪」：assignees（可审批人）、 mode（any / all / quorum）、required、timeout_seconds、on_timeout（approve / reject / expire）、 on_reject（abort / retry）。ApprovalService 与 AsyncApprovalService 把票聚合成状态跃迁并 负责超时结算；AsyncSqlApprovalStore / SqlApprovalStore 把策略与票落到关系库—— 查重与插入合并成一条语句，同一身份不可能投进两票。  |
| [上下文压缩（失败降级）](#agentkitcompress) | 可用 | 历史超过阈值时，把最早的一段对话压成**一条摘要**再发给模型；最近几条保留原文。摘要失败（超时 / 供应商 500 / 返回空）一律降级为截断，调用方永远拿到一个可用的历史。 |
| [异步节点与 AsyncEngine](#agentkitengine-async) | 可用 | 接口 AsyncEngine.arun() 是 Engine.run() 的协程版：节点以 `await` 调用，`async def` 与普通函数都能注册（先看返回值是否 awaitable，再决定 await 不 await）。同步引擎跑同一个 `async def` 节点**不报错**——它拿到的是一个协程对象，当成状态更新继续往下走，最终算出一个错答案，唯一的信号是一条 `RuntimeWarning`（coroutine ... was never awaited）。 |
| [异步检查点存储](#agentkitengine-checkpoint-async) | 可用 | 异步宿主（SQLAlchemy async engine 那类）的库访问是 `await` 的。AsyncEngine 只接受异步检查点存储（`AsyncCheckpointStore` / `AsyncInterruptStore`，含内存与 SQL 两套实现），类型不对在**构造期**报 `EngineError`；`node_checkpoints=True` 才按节点写版本，默认不写。 |
| [引擎执行期发业务事件](#agentkitengine-events) | 可用 | 执行期间把 sink 放进上下文，节点与工具调 `emit(event_type, payload)` 就能发事件，返回值是 sink 给的 offset（`-1` 表示没有 sink 或 sink 抛了异常）。事件类型不限于引擎自己会发的那 9 种——`tool_started` / `llm_call` / `view` 这类业务事件走同一条通道。 |
| [运行时上下文（不进检查点的外部依赖）](#agentkitengine-runtime) | 可用 | 参数 run(runtime={...}) 把「这次运行才成立的外部依赖」（数据库连接、模型客户端、会话对象、取消句柄）放进上下文，节点用 `runtime_get(key, default)` 取；缺省返回 `None` 而不是抛错。它**不进 state、不进检查点**，恢复时要重新传。 |
| [提示词模板、少样本与系统提示预算](#agentkitprompt) | 可用 | 提示词模板（只替换声明过的变量，未声明的花括号原样保留，避免 JSON 示例被 str.format 破坏）、少样本消息序列（user/assistant 成对，不拼成一段文本）、系统提示字符预算（超预算时优先退到句子/段落边界，退得太多就硬截，并带「已截断」标记）。 |
| [检索式注入（按 query 捞原话）](#agentkitrecall) | 可用 | 从早期历史里按 query 捞出最相关的几条**原话**，拼成一条可插入的消息（带「【相关历史片段】」前缀）。默认用字符 bigram 覆盖率打分，只用标准库；要向量相似度就注入自己的 `scorer`。 |
| [执行重放（模型响应 tape）](#agentkitreplay) | 可用 | 把一次模型调用的完整响应录成 tape（单文件 JSON，按请求内容哈希索引），之后用**同一份请求**放回来，逐 chunk 一致。`record` 打真实模型并落盘，`replay` 的 provider 是 `None`——回放这条路径上没有任何供应商可打，所以 CI 里不需要 API key。 |
| [工具调用序列对比（执行重放的 A 层）](#agentkitreplay-sequence) | 可用 | 同输入跑两遍，比**模型的工具调用序列**——还是不是按原来的顺序调同样的工具、传同样的参数。基准可以从 tape 里直接读（`tool_sequence_from_chunks`），也可以来自上一次真实执行（`tool_sequence` 读 `AgentEvent` 流）。结论给一个布尔，证据给「首个分歧在第几位、哪种形态、参数路径从什么变成了什么」。 |
| [后台执行与事件级断线续推](#agentkitstream) | 可用 | 把一次执行的每个节点事件（RUN_START / NODE_START / NODE_END / NODE_ERROR / INTERRUPT / RESUME / RUN_END）按 seq 写进 ExecutionStore，客户端带 Last-Event-ID 重连时从断点接着收，而不是从头重放一遍。 |
| [结构化输出（三级降级）](#agentkitstructured) | 可用 | 用 ResponseFormat 声明 JSON Schema，StructuredRunner 按 json_schema → json_object → 提示词兜底三级链拿到结构化结果；失败时带原文和走了哪条路（via / repairs）返回，不静默吞掉。 |
| [手写 Schema 的工具接入](#agentkittool-from-schema) | 可用 | 宿主已有的工具常是「schema 手写在注册表里、handler 只收一个 params dict」。`ToolSpec.from_schema(fn, id=, parameters=, pass_params=True)` 让它们直接接进来，不必改写签名。对照的是 `from_function` 从类型注解推导：注解是裸 dict 时构造期报 `UnsupportedTypeError`，是 `dict[str, Any]` 时 schema 里只有 params 一个字段、模型看不到真正的参数。 |
| [工具参数凑齐即产出](#agentkittool-incremental) | 可用 | OpenAI 兼容适配器解析 SSE 时，某个工具调用的参数一旦能 `json.loads` 成功就单独产出一片 `ModelChunk(delta_tool_calls=...)`，不等整个响应写完；末尾只补还没产出的（参数始终不完整的走 `__raw_arguments__` 兑底）。 |
| [工具定义与参数校验](#agentkittool-schema) | 可用 | 用 @tool 装饰器把 Python 函数变成工具，自动生成 JSON Schema 并按 Schema 校验模型传来的参数。 |
| [工具分层下发](#agentkittool-tiering) | 可用 | 把完整工具清单转成三层形状：常驻（完整 schema）、延迟（仍在 tools 数组里，但 input_schema 换空壳、description 截断并追「需先查参数」标记）、已激活（被检索过的升级回完整 schema）。入口 `apply_tiers(tools, policy=, activated=)`，返回分层后的清单与延迟名单；下发前必须 `strip_internal` 清掉内部字段。 |
| [引擎事件自动配对成 trace span](#agentkittrace-sink) | 可用 | 一个 EventSink 实现：收到 run_start / node_start / node_end / node_error / run_end 时自动开合 Span，跑完就能拿到一棵完整 span 树。 |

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
| `max_steps` | `integer` | 否 | 最多几轮，不填用服务端默认（4）。脚本 provider 每轮都要先发一次工具调用再作答，所以至少要 2 轮才收敛；想专门看「超预算」这条路径，把它改成 1<br>例：`"2"` |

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

<a id="agentkitapproval"></a>

### 人工审批与检查点中断恢复

- 标识：`agentkit.approval`
- 状态：**可用**

**是什么。** 执行到敏感节点时抛 NodeInterrupt 落下检查点与待审批记录；批准后带 fencing token 从检查点恢复，同一条审批第二次恢复必须被拒。响应里给出 side_effects.commit_executions（副作用实际执行次数）与 resume_again.rejected。

**解决什么。** 审批最容易在演示里被跳过——大家通常只验证「工具能调」，不验证「没批的时候真的没执行」「批了之后真的只执行一次」。把中断落在检查点而不是在业务函数里阻塞，超时、重试、并发才不会咬人；恢复时用 fencing token 拒绝迟到的旧执行，避免两个执行同时恢复、后写覆盖先写。

**不做什么。** 不做审批 UI 与审批人目录（决策在宿主）；不做审批策略 DSL；不替宿主决定超时后是自动拒绝还是自动批准。

#### SDK 用法

```python
from apexpilot.agentkit.checkpoint import (
    AlreadyResumedError,
    InterruptStatus,
    MemoryCheckpointStore,
    MemoryInterruptStore,
)

# 执行器遇到 NodeInterrupt 时把状态写进 CheckpointStore，并往 InterruptStore
# 登记一条待审批记录；恢复时按 approval_id 认领，认领过的再认领会抛
# AlreadyResumedError —— 这就是「批准只算一次」的落地方式。
checkpoints, interrupts = MemoryCheckpointStore(), MemoryInterruptStore()
print(InterruptStatus.APPROVED.value, AlreadyResumedError.__name__)
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/agent/resume -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"approver":"alice","target":"prod.yaml"}'
# => {"resumed":{"committed":true},"side_effects":{"commit_executions":1},
#     "resume_again":{"rejected":true,"type":"already_resumed"},...}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `approver` | `string` | 否 | 批准人，默认 alice<br>例：`"alice"` |
| `target` | `string` | 否 | 待变更的目标，仅用于展示这次审批针对什么<br>例：`"prod.yaml"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `interrupted` | `object` | 否 | 中断点状态、节点与请求说明 |
| `waiting` | `array<object>` | 否 | 落下的待审批记录（approval_id / status / request / node_id） |
| `resumed` | `object` | 否 | 恢复后的状态，committed 表示副作用是否真的发生 |
| `side_effects.commit_executions` | `integer` | 否 | 提交节点实际执行次数，必须是 1 |
| `resume_again.rejected` | `boolean` | 否 | 同一条审批再恢复一次是否被拒，必须是 true |
| `timeline` | `array<object>` | 否 | draft → gate → commit 的时间线 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `already_resumed` | 同一条审批重复恢复被 fencing token 拒绝 | 运行面板即可——它会在同一次调用里用同一个 approval_id 再恢复一次 |
| `HTTP_401` | 未携带凭证 / scope 不足 | 清掉登录态后运行 |

相关：`agentkit.agent-run`、`agentkit.tool-schema`

<a id="agentkitapproval-policy"></a>

### 审批策略与多签（同步 / 异步服务）

- 标识：`agentkit.approval-policy`
- 状态：**可用**

**是什么。** ApprovalPolicy 描述「等谁、等几个、超时怎么办、驳回后去哪」：assignees（可审批人）、 mode（any / all / quorum）、required、timeout_seconds、on_timeout（approve / reject / expire）、 on_reject（abort / retry）。ApprovalService 与 AsyncApprovalService 把票聚合成状态跃迁并 负责超时结算；AsyncSqlApprovalStore / SqlApprovalStore 把策略与票落到关系库—— 查重与插入合并成一条语句，同一身份不可能投进两票。


**解决什么。** 多签的意义是「没有人强烈反对」，所以否决优先：赞成票已经够数，只要有人反对就否决。 超时默认不替人做决定（expire 只标记过期）；「读的时候惰性结算」让调用方永远看不到一条 过了截止时间却仍标 pending 的记录——否则每个读的地方都得自己判一次过期，总有一处会忘。 异步版是给服务端用的：把同步实现塞进事件循环，多会话并发时一个慢查询会卡住所有对话。


**不做什么。** 不做审批 UI 与审批人目录（决策在宿主）；不起后台线程定时扫（超时靠读时结算 + 显式 sweep_expired）；不替调用方决定驳回后怎么走——只回答 should_retry。


#### SDK 用法

```python
import asyncio
from apexpilot.agentkit.approval import (
    ApprovalMode,
    ApprovalPolicy,
    AsyncApprovalService,
    AsyncMemoryApprovalStore,
    Decision,
    TimeoutAction,
)
from apexpilot.agentkit.checkpoint import AsyncMemoryInterruptStore, PendingInterrupt

async def main() -> None:
    interrupts = AsyncMemoryInterruptStore()
    service = AsyncApprovalService(interrupts, AsyncMemoryApprovalStore())

    await interrupts.create(PendingInterrupt(
        approval_id="ap-1", thread_id="t1", checkpoint_version=1, node_id="approve",
    ))
    await service.open("ap-1", ApprovalPolicy(
        assignees=("u1", "u2"),
        mode=ApprovalMode.ALL,
        timeout_seconds=600,
        on_timeout=TimeoutAction.REJECT,
    ))

    first = await service.decide("ap-1", "u1", Decision.APPROVE)
    print(first.status)                        # 会签：单人批准仍是 PENDING
    print(await service.should_retry("ap-1"))  # 驳回后要不要重跑节点

asyncio.run(main())
```

#### HTTP 用法

```bash
# 审批的业务决策在宿主；对外接口若需要，由宿主的审批路由提供。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `policy.assignees` | `array<string>` | 否 | 可审批人；为空表示不限定身份（ALL 会签模式下必须非空）<br>例：`"[\"u1\", \"u2\"]"` |
| `policy.mode` | `string` | 否 | 几个人同意才算通过（any / all / quorum）<br>例：`"all"` |
| `policy.required` | `integer` | 否 | quorum 模式需要的批准票数<br>例：`"2"` |
| `policy.timeout_seconds` | `number` | 否 | 截止时间（秒）；为空表示不设期限<br>例：`"600"` |
| `policy.on_timeout` | `string` | 否 | 超时怎么办（approve / reject / expire，默认 expire）<br>例：`"reject"` |
| `policy.on_reject` | `string` | 否 | 驳回后执行往哪走（abort / retry）<br>例：`"retry"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `ApprovalRequest` | `object` | 否 | approval_id / policy / deadline |
| `PendingInterrupt` | `object` | 否 | 审批记录（status / resolved_by / reason / resumed_at 等） |
| `decisions` | `array<object>` | 否 | 每张票（approver / decision / reason / at），按投票先后 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `UNAUTHORIZED_APPROVER` | 投票人不在 assignees 里 | 用 intrusder 身份对只授权 u1 的审批投票 |
| `DUPLICATE_DECISION` | 同一身份重复投票 | 同一 approver 对同一 approval_id 投两次 |
| `ALREADY_RESOLVED` | 审批已结算后再投票 | 已 APPROVED 的审批再投一次 |
| `UNKNOWN_POLICY` | 该 approval_id 没有挂策略 | 直接 should_retry 一个没 open 过的 id |

相关：`agentkit.approval`、`agentkit.engine-checkpoint-async`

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

<a id="agentkitengine-async"></a>

### 异步节点与 AsyncEngine

- 标识：`agentkit.engine-async`
- 状态：**可用**

**是什么。** 接口 AsyncEngine.arun() 是 Engine.run() 的协程版：节点以 `await` 调用，`async def` 与普通函数都能注册（先看返回值是否 awaitable，再决定 await 不 await）。同步引擎跑同一个 `async def` 节点**不报错**——它拿到的是一个协程对象，当成状态更新继续往下走，最终算出一个错答案，唯一的信号是一条 `RuntimeWarning`（coroutine ... was never awaited）。

**解决什么。** 异步宿主的节点要 `await` 数据库、`await` 模型。把它塞进同步引擎不会失败得很响，而是静默算错——这类故障最难查：状态是 `done`、没有异常、只有一条容易被日志淹掉的 RuntimeWarning。所以「异步节点必须交给异步引擎」要能一次点出来，而不是靠人记住。

**不做什么。** 不做 `asyncio.run` 之外的事件循环管理（宿主决定跑在哪个 loop）；不把同步节点改造成异步（同步节点在 AsyncEngine 里直接调用，不额外包一层线程）；不做并发调度策略（那是图分支的事）。

#### SDK 用法

```python
import asyncio
from apexpilot.agentkit.engine import AsyncEngine, Engine

async def fetch_node(config, state):
    await asyncio.sleep(0.05)        # 真实的 await
    return {"docs": ["退款政策"]}

engine = AsyncEngine(graph, registry, RouterRegistry())
result = await engine.arun(run_id="async-ok")

# 反例：同一个节点函数交给同步引擎 —— 状态是 done，但下游拿到的是协程对象
Engine(graph, registry, RouterRegistry()).run(run_id="sync-bad")
```

#### HTTP 用法

```bash
POST /agent/engine-async —— 同一张图、同一个 `async def` 节点函数跑两遍（AsyncEngine / 同步 Engine），并排返回两者的状态、耗时与 RuntimeWarning。
```

#### 输入

无输入参数。

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `async` | `object` | 否 | AsyncEngine 那一轮：status、state（answer 为「共 2 条」）、总耗时、以及节点里那次 await 的实测秒数 |
| `sync` | `object` | 否 | 同步 Engine 跑同一张图：status 同样是 done，但 answer 与异步那轮不同（silently_wrong=true），附捕获到的 RuntimeWarning 文本 |
| `graph` | `object` | 否 | 图标识与节点数，证明两轮用的是同一张图 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `ENGINE_NODE_ERROR` | 节点抛错时照常上报 | 异步节点内部 `raise` 与同步节点一致处理（await 不改变错误语义） |
| `COROUTINE_NEVER_AWAITED` | 同步引擎不会报这个错，只发 RuntimeWarning | 把 async def 节点交给 Engine.run()；状态照常变 done，结果已错 |

相关：`agentkit.engine-events`、`agentkit.engine-checkpoint-async`

<a id="agentkitengine-checkpoint-async"></a>

### 异步检查点存储

- 标识：`agentkit.engine-checkpoint-async`
- 状态：**可用**

**是什么。** 异步宿主（SQLAlchemy async engine 那类）的库访问是 `await` 的。AsyncEngine 只接受异步检查点存储（`AsyncCheckpointStore` / `AsyncInterruptStore`，含内存与 SQL 两套实现），类型不对在**构造期**报 `EngineError`；`node_checkpoints=True` 才按节点写版本，默认不写。

**解决什么。** 把同步 store 塞进 AsyncEngine，会在 `await` 里做同步 IO——单机看不出问题，多会话并发时表现为「一个慢查询卡住所有对话」。同步与异步 store 的方法名完全一致（`save` / `load` / `latest`），`isinstance` 分不出来，只能在构造期看那个方法是不是协程函数。至于「默认不写节点检查点」：写检查点是有成本的，不声明就当没有。

**不做什么。** 不替宿主做 `to_thread` 包装（那会把同步 IO 藏起来，正是要避免的事）；不合并同步与异步两套协议（二者语义相同、类型不同，宿主按自己的库选一套）；不保证跨进程一致性（那是存储实现的事）。

#### SDK 用法

```python
from apexpilot.agentkit.engine import AsyncEngine
from apexpilot.agentkit.checkpoint import AsyncMemoryCheckpointStore, AsyncMemoryInterruptStore

store = AsyncMemoryCheckpointStore()
engine = AsyncEngine(
    graph, registry, RouterRegistry(),
    checkpoints=store, interrupts=AsyncMemoryInterruptStore(),
    thread_id="chat-1", node_checkpoints=True,
)
await engine.arun(run_id="chat-1-turn-3")
latest = await store.latest("chat-1")

# 同步 store 会被拒（构造期，不是运行期）
AsyncEngine(graph, registry, RouterRegistry(),
            checkpoints=MemoryCheckpointStore(),
            interrupts=MemoryInterruptStore())
```

#### HTTP 用法

```bash
POST /agent/engine-checkpoint —— 真跑一张两节点异步图：开 node_checkpoints 看版本递增、关掉看历史为空，并把「传同步 store」的构造期报错文本原样返回。
```

#### 输入

无输入参数。

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `store` | `object` | 否 | 内存异步 store 的表名、版本列表（[1, 2]）、最新版本号与历史条数 |
| `node_checkpoints_off` | `object` | 否 | 不写 node_checkpoints 时的版本列表，应为空——默认不写是有意的 |
| `sync_store_rejected` | `string` | 否 | 把同步 store 传给 AsyncEngine 时的 EngineError 原文（构造期拦下） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `ENGINE_ERROR` | 必须是异步实现（AsyncCheckpointStore / AsyncInterruptStore） | 给 AsyncEngine 传同步 store；在构造期报错，不等到第一个节点 |
| `ENGINE_ERROR` | checkpoints 与 interrupts 必须同时提供或同时省略 | 只给一半会导致「能存不能恢复」，所以构造期就拒 |

相关：`agentkit.engine-async`、`agentkit.approval`、`agentkit.engine-runtime`

<a id="agentkitengine-events"></a>

### 引擎执行期发业务事件

- 标识：`agentkit.engine-events`
- 状态：**可用**

**是什么。** 执行期间把 sink 放进上下文，节点与工具调 `emit(event_type, payload)` 就能发事件，返回值是 sink 给的 offset（`-1` 表示没有 sink 或 sink 抛了异常）。事件类型不限于引擎自己会发的那 9 种——`tool_started` / `llm_call` / `view` 这类业务事件走同一条通道。

**解决什么。** 引擎只发 run / node 级生命周期事件，业务事件（「正在调用哪个工具」「模型开始输出了」）没有出口。让业务代码自己持有 sink 又不现实——节点与工具的签名是业务定的（本项目是 `(config, state)`），sink 要一路穿过所有调用层，加参数等于改所有节点。放进上下文后，深层代码拿得到，签名一个都不用改；不注入时零开销。

**不做什么。** 不校验事件类型（业务方想发什么就发什么）；不做去重与顺序保证（那是存储层的事）；不替宿主决定事件存到哪、推给谁。`emit` 吞掉 sink 异常只记日志——观察者故障不该毁掉业务执行，这条兜底不能交给每个宿主自己写。

#### SDK 用法

```python
from apexpilot.agentkit.engine import emit, event_scope, current_event_sink

def my_node(config, state):
    offset = emit("tool_started", {"tool": "search", "args": {"q": "退款政策"}})
    return {"plan": ["查文档"]}

sink = lambda event_type, payload, checkpoint=None: store.append(event_type, payload)
engine.run(on_event=sink)          # 引擎在 run 期间建立作用域，节点里 emit 直接可用

# 宿主自己跑循环（不经引擎）时，手工包一层
with event_scope(sink):
    emit("view", {"page": "settings"})
```

#### HTTP 用法

```bash
POST /agent/engine-events —— 真跑一张两节点图，节点里发两条业务事件；响应同时给出没有 sink 时的 -1、sink 抛异常「不中断执行」、执行结束后上下文已复位、以及手工 event_scope 也能发。
```

#### 输入

无输入参数。

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `business_events` | `array` | 否 | 节点里发出来的业务事件（type 不在引擎 EVENT_TYPES 里的那些），按发送顺序 |
| `offsets` | `array` | 否 | 有 sink 那一轮里每次 emit 的返回值。都是 sink 给的 offset |
| `without_sink_offsets` | `array` | 否 | 同一张图不给 on_event 再跑一轮时，节点里同样的 emit 的返回值，全是 -1 |
| `no_sink_offset` | `integer` | 否 | 脱离作用域调用 emit 的返回值，恒为 -1（不报错、不丢弃业务） |
| `sink_failure` | `object` | 否 | sink 抛异常那一次的结果：offset 为 -1，且后续节点照常执行（survived=true） |
| `after_run_sink_is_none` | `boolean` | 否 | 执行结束后上下文是否已复位。false 说明作用域漏了出栈，会把 sink 泄给下一个请求。 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `NONE_RAISED` | emit 不向上抛异常 | sink 内部抛异常时只记 warning 日志并返回 -1，业务执行继续 |
| `ENGINE_NODE_ERROR` | 节点自身抛出的异常仍然照常向上冒 | emit 的兜底只包住 sink 调用，节点里的业务错误不会被吞掉 |

相关：`agentkit.trace-sink`

<a id="agentkitengine-runtime"></a>

### 运行时上下文（不进检查点的外部依赖）

- 标识：`agentkit.engine-runtime`
- 状态：**可用**

**是什么。** 参数 run(runtime={...}) 把「这次运行才成立的外部依赖」（数据库连接、模型客户端、会话对象、取消句柄）放进上下文，节点用 `runtime_get(key, default)` 取；缺省返回 `None` 而不是抛错。它**不进 state、不进检查点**，恢复时要重新传。

**解决什么。** 三层的东西必须分开：state 每次运行给、要过检查点；`NodeSpec.config` 构造期定型、每次运行都一样；runtime 每次运行不同、且多半不可序列化。把连接对象塞进 state，第一次落检查点就会失败；即便能序列化，恢复出来的也是**上一条进程**的连接。放进上下文则不必改任何节点签名。

**不做什么。** 不做依赖注入容器（取值由节点自己做，SDK 只提供读写）；不校验 key 是否存在（缺省即 None，节点自己决定缺了怎么办）；不参与检查点序列化与恢复（恢复时必须由调用方重新传）。

#### SDK 用法

```python
from apexpilot.agentkit.engine import runtime_get

def lookup_node(config, state):
    db = runtime_get("db")                 # 缺省是 None
    if db is None:
        return {"rows": [], "db_present": False}
    return {"rows": db.find(config.get("key")), "db_present": True}

engine.run(run_id="r1", runtime={"db": conn, "session_id": "s-42"})
```

#### HTTP 用法

```bash
POST /agent/engine-runtime —— 真跑两遍同一张图：带 runtime 与不带 runtime；再把检查点里出现过的 state 键列出来，证明 runtime 的键不在其中。
```

#### 输入

无输入参数。

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `with_runtime` | `object` | 否 | 带 runtime 那一轮：db_present=true、rows 有结果、db_queries 记录节点真的调了外部依赖 |
| `without_runtime` | `object` | 否 | 不带 runtime 那一轮：同一个节点函数照样跑，db_present=false（缺省 None，不是抛错） |
| `checkpoint` | `object` | 否 | 检查点版本号与出现过的 state 键；runtime_keys_present 为空才是对的 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `NONE_RAISED` | 取不到的 runtime 键不报错 | 调 runtime_get("nope") 返回 None——由节点决定缺了怎么办，SDK 不替它抛 |
| `ENGINE_CHECKPOINT_ERROR` | 把不可序列化对象放进 state 时落检查点失败 | 这是 runtime 存在的理由：连接对象进 state 会在第一次落检查点时报错 |

相关：`agentkit.engine-async`、`agentkit.approval`

<a id="agentkitprompt"></a>

### 提示词模板、少样本与系统提示预算

- 标识：`agentkit.prompt`
- 状态：**可用**

**是什么。** 提示词模板（只替换声明过的变量，未声明的花括号原样保留，避免 JSON 示例被 str.format 破坏）、少样本消息序列（user/assistant 成对，不拼成一段文本）、系统提示字符预算（超预算时优先退到句子/段落边界，退得太多就硬截，并带「已截断」标记）。

**解决什么。** 提示词是每轮都付的钱。模型侧的截断你**看不到丢了什么**，也不带标记；提示词里常写 JSON 示例，用 str.format 会让 `{"a": 1}` 变成 KeyError。这三件事都不改变行为、只在提示词变短或报错误时才显形，所以要有入口一次点出来。

**不做什么。** 不做提示词的段落编排（哪些段落、什么顺序、静态/动态分流都是宿主的产品结构）；不做按 token 的精确预算（那是 tokenizer 的事）；不做变量拼错时的静默兜底（声明了没给值直接报错，并一次列全）。

#### SDK 用法

```python
from apexpilot.agentkit.prompt import PromptTemplate, FewShot, apply_budget

template = PromptTemplate(
    text="你是 {name}，只回答与 {domain} 相关的问题。",
    variables={"name": "助手", "domain": "售后"},
    examples=(FewShot(user="退货怎么走？", assistant="在订单页点申请退货。"),),
    max_system_chars=2000,
)
messages = template.messages(user="耳机坏了能换吗")
text = apply_budget(long_text, 60, suffix="…")   # 退到句子边界，退太多就硬截
```

#### HTTP 用法

```bash
暂无独立 HTTP 入口；宿主按段落渲染时调用 apply_budget。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `text` | `string` | 是 | 待渲染的模板正文，花括号里的名字必须是已声明的变量<br>例：`"你是 {name}，只回答与 {domain} 相关的问题。"` |
| `variables` | `object` | 否 | 变量默认值；调用时可用 overrides 覆盖，声明了却没给值会一次列出全部缺失项<br>例：`"{\"name\": \"助手\", \"domain\": \"售后\"}"` |
| `max_system_chars` | `integer` | 否 | 系统提示字符预算；超预算时先退到句子/段落边界，退得太多就硬截并带标记<br>例：`2000` |
| `budget` | `integer` | 否 | 直接调用 apply_budget 时的字符上限<br>例：`60` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `messages` | `array` | 否 | 渲染后的消息序列（少样本 user/assistant 成对展开，再接本轮 user 消息） |
| `text` | `string` | 否 | 应用预算后的正文；发生截断时末尾带「已截断」标记，标记长度计入预算 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `prompt` | 模板里声明了变量但没有给值（一次列出全部缺失的变量名，而不是逐个抛） | PromptTemplate(text="你是 {name}").messages() 不传 name |
| `prompt` | FewShot.user 或 FewShot.assistant 不是非空字符串 | FewShot(user="", assistant="在订单页点申请退货。") |
| `prompt` | PromptTemplate.text 为空，或 max_system_chars 小于 1 | PromptTemplate(text="", max_system_chars=0) |

相关：`agentkit.compress`、`agentkit.agent-run`

<a id="agentkitrecall"></a>

### 检索式注入（按 query 捞原话）

- 标识：`agentkit.recall`
- 状态：**可用**

**是什么。** 从早期历史里按 query 捞出最相关的几条**原话**，拼成一条可插入的消息（带「【相关历史片段】」前缀）。默认用字符 bigram 覆盖率打分，只用标准库；要向量相似度就注入自己的 `scorer`。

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

<a id="agentkitstream"></a>

### 后台执行与事件级断线续推

- 标识：`agentkit.stream`
- 状态：**可用**

**是什么。** 把一次执行的每个节点事件（RUN_START / NODE_START / NODE_END / NODE_ERROR / INTERRUPT / RESUME / RUN_END）按 seq 写进 ExecutionStore，客户端带 Last-Event-ID 重连时从断点接着收，而不是从头重放一遍。

**解决什么。** 长任务断线后从头收，等于把已经处理过的事件再处理一次——副作用翻倍且日志上看不出谁赢了。事件级重放靠显式游标，和「模型响应 tape 重放」（agentkit.replay）是两件不同的事：前者是过程可见性，后者是 CI 确定性。事件流的 SSE / WS 两条传输共用这里的 seq 口径。

**不做什么。** 不做事件的业务消费与去重（由订阅方决定）；不做跨进程事件存储（由宿主换 ExecutionStore 实现）；不把事件总线当外部消息通道用。

#### SDK 用法

```python
from apexpilot.agentkit.stream import (
    InvalidLastEventIdError, MemoryExecutionStore, StreamEvent, StreamSession,
)

# StreamSession(handle, last_event_id=...) 从游标之后读；
# last_event_id 非法时抛 InvalidLastEventIdError，而不是静默从头开始。
print(StreamSession.__name__, MemoryExecutionStore.__name__, StreamEvent.__name__)
```

#### HTTP 用法

```bash
# 没有独立 HTTP 端点：SSE / WS 传输由 gateway/event 暴露，底层事件序列在这里。
# 试验台里 /events/subscribe（SSE）与 event.ws 面板是它的两个视图；
# 行为由 sdk/tests/test_stream.py 钉住。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `last_event_id` | `string \| integer \| null` | 否 | 断线重连游标；空值表示从头读<br>例：`42` |
| `batch_size` | `integer` | 否 | 每次从 store 取多少条，默认 64<br>例：`64` |
| `poll_timeout` | `number` | 否 | 等待新事件的轮询间隔，默认 0.05 秒<br>例：`0.05` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `events` | `array<StreamEvent>` | 否 | 按 seq 递增的事件，每条带类型、节点与时间戳 |
| `seq` | `integer` | 否 | 当前游标，客户端把它当 Last-Event-ID 回传 |
| `terminal` | `boolean` | 否 | 是否已收到 RUN_END / NODE_ERROR 之类的终止事件 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `InvalidLastEventIdError` | 游标不是合法序号，或指向已被清理的事件 | 跑 tests/test_stream.py 的非法游标用例；必须报错，不能静默从头重放 |
| `ExecutionNotStartedError` | 执行还没开始就尝试订阅 | 跑同一测试文件里的未启动用例 |

相关：`event.subscribe`、`event.ws`

<a id="agentkitstructured"></a>

### 结构化输出（三级降级）

- 标识：`agentkit.structured`
- 状态：**可用**

**是什么。** 用 ResponseFormat 声明 JSON Schema，StructuredRunner 按 json_schema → json_object → 提示词兜底三级链拿到结构化结果；失败时带原文和走了哪条路（via / repairs）返回，不静默吞掉。

**解决什么。** 让模型"返回 JSON"光靠提示词不可靠——中转可能不支持 response_format，模型也可能第一次输出不合 schema。三级降级把这条链变成可观察的一次调用：排障时能看到走了哪级、修了几次，而不是拿到一个不知道从哪来的字典。与流式互斥是硬约束：流式片段无法在途中校验完整对象，强行允许只会得到半截 JSON。

**不做什么。** 不与流式同时启用（配置期抛 StructuredRequiresNonStreamError）；不做任意 JSON Schema 子集之外的校验（只支持 object / array / string / integer / number / boolean / null 与 required / properties / items / enum）；不替业务决定字段含义，只保证形状与类型。

#### SDK 用法

```python
# runnable: 本片段自包含，test_docs_snippets.py 会真跑一遍
from apexpilot.agentkit import ResponseFormat
from apexpilot.agentkit.structured import StructuredRunner

fmt = ResponseFormat(
    schema={
        "type": "object",
        "properties": {"ok": {"type": "boolean"}, "reason": {"type": "string"}},
        "required": ["ok"],
    },
    repair_attempts=1,
)
print(fmt.enabled, fmt.kind)  # True json_schema

# 交给 StructuredRunner 跑一轮：
# result = asyncio.run(StructuredRunner(agent, fmt).run(messages))
# result.value 是通过校验的对象；result.via 说明走了哪级；result.repairs 是修复次数。
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# 合法输出
curl -s -X POST localhost:8000/agent/structured -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"bad":false}'
# => {"ok":true,"value":{"ok":true},"via":"json_object","repairs":0,"calls":1}

# 故意让 ok 不是布尔值：修复 1 次后仍失败
curl -s -X POST localhost:8000/agent/structured -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"bad":true}'
# => {"ok":false,"error_code":"structured_output_invalid",
#     "errors":["$.ok: 期望 boolean，实际 str"],"calls":2}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `schema` | `object` | 是 | JSON Schema（type / properties / required / items / enum），kind=json_schema 时必填<br>例：`"{\"type\":\"object\",\"properties\":{\"ok\":{\"type\":\"boolean\"}},\"required\":[\"ok\"]}"` |
| `kind` | `enum(json_schema\|json_object\|none)` | 否 | 想要的形状；none 等于不启用，默认 json_schema<br>例：`"json_schema"` |
| `repair_attempts` | `integer` | 否 | 输出不合 schema 时让模型修几次，默认 1，不能为负<br>例：`1` |
| `strict` | `boolean` | 否 | 严格模式，默认 true<br>例：`true` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `value` | `object` | 否 | 通过校验的结构化结果 |
| `via` | `string` | 否 | 实际走了哪一级（json_schema / json_object / instruction） |
| `repairs` | `integer` | 否 | 修了几次才通过 |
| `response` | `object` | 否 | 原始模型响应，排障时看原文 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `structured_requires_non_stream` | 流式与结构化同时启用（配置错误） | 给 StructuredRunner 传一个开启 stream 的调用 |
| `structured_output_invalid` | 输出不合 schema 且修复次数用尽（带原文） | 让 provider 始终返回非 JSON，repair_attempts=0 |

相关：`agentkit.agent-run`、`agentkit.tool-schema`

<a id="agentkittool-from-schema"></a>

### 手写 Schema 的工具接入

- 标识：`agentkit.tool-from-schema`
- 状态：**可用**

**是什么。** 宿主已有的工具常是「schema 手写在注册表里、handler 只收一个 params dict」。`ToolSpec.from_schema(fn, id=, parameters=, pass_params=True)` 让它们直接接进来，不必改写签名。对照的是 `from_function` 从类型注解推导：注解是裸 dict 时构造期报 `UnsupportedTypeError`，是 `dict[str, Any]` 时 schema 里只有 params 一个字段、模型看不到真正的参数。

**解决什么。** 两种失败方式都不体面：一种在启动时直接报错（还算好），另一种**不报错但工具等于白给**——模型看到「传一个对象」，只能瞎猜字段名。把两条路并排展示，才能让人相信「接不进来」不是用法问题。

**不做什么。** 不校验宿主给的 Schema 语义（只要求是含 type/properties 的对象，合法的 JSON Schema 由宿主负责）；不做签名改写（handler 保持原样，调用器在构造期选定）；不隐式做参数类型转换（`ainvoke` 严格按 Schema 校验，`spec(...)` 直接调用不校验）。

#### SDK 用法

```python
from apexpilot.agentkit.tool import ToolSpec

async def handler(params: dict) -> dict:
    return {"ok": True, "got": params}

spec = ToolSpec.from_schema(
    handler,
    id="legacy.handler",
    description="手写注册表里的工具",
    parameters={
        "type": "object",
        "properties": {"path": {"type": "string"}, "overwrite": {"type": "boolean"}},
        "required": ["path"],
    },
)
await spec.ainvoke({"path": "a.py"})   # 走 Schema 校验，失败返回 ToolResult(ok=False)
spec({"path": "a.py"})                # 直接调底层函数，不校验
```

#### HTTP 用法

```bash
POST /agent/tool-from-schema —— 一次给齐三种情形：裸 dict 注解报什么错、dict[str, Any] 推出来的 schema 长什么样、from_schema 接进来后字段是否完整，以及 `ainvoke` 对缺必填字段的拒绝文本。
```

#### 输入

无输入参数。

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `from_function_bare_dict` | `object` | 否 | 裸 dict 注解时 from_function 抛出的错误类型与原文 |
| `from_function_typed_dict` | `object` | 否 | dict[str, Any] 注解推出来的 parameters 与「模型能看到的字段」——只有 params 一个 |
| `from_schema` | `object` | 否 | from_schema 接进来后的完整 parameters 与可见字段（overwrite / path） |
| `invoke` | `object` | 否 | 正常参数走 ainvoke 的返回值；缺必填字段时返回 ok=false 与错误文本 |
| `proxied` | `object` | 否 | 元信息代理：callable(spec)、spec.__name__、spec.id，以及未知属性仍然抛 AttributeError |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `UNSUPPORTED_TYPE` | 参数注解不支持生成 JSON Schema | from_function 收到裸 dict（缺 key 类型）时在构造期报错 |
| `TOOL_ARGUMENT_INVALID` | 工具参数校验失败 | ainvoke 缺必填字段或类型不对；错误按字段列出，不抛异常而是返回 ok=false |

相关：`agentkit.tool-schema`、`agentkit.tool-tiering`

<a id="agentkittool-incremental"></a>

### 工具参数凑齐即产出

- 标识：`agentkit.tool-incremental`
- 状态：**可用**

**是什么。** OpenAI 兼容适配器解析 SSE 时，某个工具调用的参数一旦能 `json.loads` 成功就单独产出一片 `ModelChunk(delta_tool_calls=...)`，不等整个响应写完；末尾只补还没产出的（参数始终不完整的走 `__raw_arguments__` 兑底）。

**解决什么。** 对大参数工具（写文件、发长消息）来说，「等流结束再执行」和「参数一完整就执行」的感知延迟差一秒以上。判据选「真能 json.loads」而不是数括号：分片拼接过程中的半截参数（比如 path 的值只给了开头一半）解析必然失败，正好区分「还差一半」和「完整了」，不用自己维护括号计数状态机。

**不做什么。** 不猜残缺参数（解析不成功就等下一片，不做尽力而为的补全）；不保证多个工具同时完成时的顺序（按下标递增产出，不按完成先后）；不改上层聚合（BaseModelProvider.ainvoke 本来就是 extend，不受影响）。

#### SDK 用法

```python
from apexpilot.providers import OpenAICompatibleProvider

provider = OpenAICompatibleProvider(api_key="sk-...", model="gpt-4o-mini")
async for chunk in provider.astream([Message.user("写个文件再跑测试")]):
    for call in chunk.delta_tool_calls:
        # 这里拿到的参数已经是完整 dict，可以立即执行
        await run_tool(call.name, call.arguments)
```

#### HTTP 用法

```bash
POST /agent/tool-incremental —— 用注入的 transport 造一段分片流（第一个工具分三片拼参数），真跑解析并记录每个调用是在第几个 SSE 事件之后到达到调用方。
```

#### 输入

无输入参数。

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `events_total` | `integer` | 否 | 这段流一共有几个 SSE 事件（含尾部的 finish_reason 与 usage） |
| `tool_calls` | `array` | 否 | 每个调用的 name、已解析的参数、以及它是在第几个事件之后到达到调用方 |
| `early` | `object` | 否 | 首个调用到达时的事件序号，以及它是否在流结束前就到（before_stream_end） |
| `text` | `string` | 否 | 同一段流里的文本增量（工具调用与文本可以交错） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `NONE_RAISED` | 参数不完整不报错 | 解析失败就继续等下一片；直到流结束仍不完整的走 __raw_arguments__ 兑底 |
| `MODEL_UPSTREAM` | 传输层错误原样上浮 | transport 抛错时不被包成「空响应」，由调用方判断是否重试 |

相关：`model.openai-compat`、`model.stream`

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

<a id="agentkittool-tiering"></a>

### 工具分层下发

- 标识：`agentkit.tool-tiering`
- 状态：**可用**

**是什么。** 把完整工具清单转成三层形状：常驻（完整 schema）、延迟（仍在 tools 数组里，但 input_schema 换空壳、description 截断并追「需先查参数」标记）、已激活（被检索过的升级回完整 schema）。入口 `apply_tiers(tools, policy=, activated=)`，返回分层后的清单与延迟名单；下发前必须 `strip_internal` 清掉内部字段。

**解决什么。** 工具定义是**每轮都重发**的钱。实测 57 个工具时 input_schema 独占约 70% 的工具开销；接一个 40~80 工具的 MCP 还会翻倍。而它不改变行为、不报错，只表现为「账单变便宜了」或「模型忽然开始查工具定义」——两种都很难和分层这件事挂上钩，所以必须能一次点出来。

**不做什么。** 不做工具检索与激活态存储（检索用什么索引、激活态存哪、何时清理都是产品决策）；不替宿主改 system prompt（那段「没 schema 的工具要先查」的引导语归宿主）；不做按上下文长度自动分层（需要更复杂策略时实现 TierPolicy 协议）。

#### SDK 用法

```python
from apexpilot.agentkit.tiering import AlwaysOnPolicy, apply_tiers, strip_internal

policy = AlwaysOnPolicy(always_on=frozenset({"builtin.read_file", "builtin.write_file"}))
tiered, deferred = apply_tiers(tools, policy=policy, activated=["docs.search"])
payload_tools = strip_internal(tiered, keep=("name", "description", "parameters"))
# 动态注册的工具打 _always_full=True 后永不降级；宿主可用 strip_deferred_mark 存原描述
print(deferred)                             # ['billing__refund', ...]
```

#### HTTP 用法

```bash
POST /agent/tool-tiering —— 六个真工具、两个常驻：返回谁被降级、清单小了百分之几、把上一次输出再传一遍是否逐字相同（幂等），以及激活后描述是否恢复。
```

#### 输入

无输入参数。

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `tools` | `array` | 否 | 分层后的每个工具：name、deferred、has_full_schema、描述（延迟的带「需先查参数」标记） |
| `deferred_names` | `array` | 否 | 被降级的工具名（扁平化后的形式，如 docs__search） |
| `payload_chars` | `object` | 否 | 分层前 / 后的清单字符数。省的是每一轮都要付的那部分 |
| `saved_pct` | `number` | 否 | 体积下降百分比 |
| `idempotent` | `boolean` | 否 | 把上一次的输出再喂回去，结果是否逐字相同 |
| `activated_description` | `string` | 否 | 激活名单里的工具升级回完整 schema 后的描述（不应再带延迟标记） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `NONE_RAISED` | 分层本身不抛异常 | 空清单与空名单都只是「不分层」，不报错——空名单等于不分层是刻意的保守默认 |
| `TOOL_NOT_FOUND` | 名字对不上时工具会「看起来没分层」 | 名单写 id（builtin.read_file）与入参是扁平名（builtin__read_file）时靠 flatten_tool_name 反向匹配，写错则该项常驻 |

相关：`agentkit.tool-schema`

<a id="agentkittrace-sink"></a>

### 引擎事件自动配对成 trace span

- 标识：`agentkit.trace-sink`
- 状态：**可用**

**是什么。** 一个 EventSink 实现：收到 run_start / node_start / node_end / node_error / run_end 时自动开合 Span，跑完就能拿到一棵完整 span 树。

**解决什么。** kernel/trace.py 早就有 Span/Tracer，但引擎的节点事件不自动开 span，等于每个宿主都要重写一遍同样的胶水。做成 EventSink 而不是改引擎，是因为 engine/events.py 的契约明确写着「引擎只回答发生了什么，不负责存到哪、推给谁」——这样引擎一行未改、不注入时零开销、还能与存储 sink 串联。

**不做什么。** 不映射 fanout / interrupt / cancel / resume 为 span（它们没有天然的开始-结束配对，硬套会造出一堆零长度 span）；不做 span 属性写入（Tracer 目前没有 set_attribute）；不做 OTLP 导出（那是 SpanExporter 的事）。

#### SDK 用法

```python
from apexpilot.agentkit import TracingSink
from apexpilot.kernel.trace import Tracer

tracer = Tracer(app_id="demo")
sink = TracingSink(tracer)              # 也可 TracingSink(tracer, store_sink) 串联落库
await engine.run(..., on_event=sink)

for span in tracer.spans():
    print(span.name, span.parent_span_id, span.status)
# run / node:worker / node:writer，父子关系完整
```

#### HTTP 用法

```bash
这是事件侧订阅，不是 HTTP 端点。宿主把它接在引擎的 on_event 上；查询已有 span 走既有的 GET /trace/{run_id}，TracingSink 只是让那次运行真的有 span 可查。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `tracer` | `object` | 是 | 目标 Tracer 实例 |
| `downstream` | `object` | 否 | 下游 sink（通常是落库/推送那个）。本类先处理事件再转发 |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `open_spans` | `integer` | 否 | 尚未配对的 span 数。正常结束应为 0 |
| `orphan_ends` | `integer` | 否 | 找不到配对 start 的 end 事件数。子图与并发下正常 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `NONE_RAISED` | 本类不向上抛异常（EventSink 协议硬约束） | 传入脏 payload 时只会记 debug 日志，不影响业务运行 |

相关：`agentkit.agent-run`、`kernel.observability`
