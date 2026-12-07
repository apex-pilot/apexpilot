<!-- 本文件由 sdk/workbench/scripts/gen-docs.mjs 从 sdk/workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# context

共 1 项：可用 1。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [上下文组装（预算与优先级）](#contextassemble) | 可用 | 按 token 预算与优先级把系统提示、工具 schema、召回的记忆/知识、历史对话拼成一次调用的输入；输出一份台账，逐层说明「保留 / 裁剪 / 整条丢弃」。 |

---

<a id="contextassemble"></a>

### 上下文组装（预算与优先级）

- 标识：`context.assemble`
- 状态：**可用**

**是什么。** 按 token 预算与优先级把系统提示、工具 schema、召回的记忆/知识、历史对话拼成一次调用的输入；输出一份台账，逐层说明「保留 / 裁剪 / 整条丢弃」。

**解决什么。** 上下文超限不是"稍微超一点"的问题——供应商会直接拒绝或截断，而截断发生在最远的环节，排查时看不到。更麻烦的是"为什么这轮没带上那条记忆"：没有台账时只能猜，有台账时一眼就看到 memory:profile dropped。所以预算、优先级、台账三件缺一不可。

**不做什么。** 不做模板库的版本管理与 A/B（内容资产属宿主，SDK 只给 TemplateSource.get）；不做摘要（那是 compress_history 的事，组装的输入已经是压过的历史）；不自带精确分词器（HeuristicCounter 保守估算，精确计数由宿主注入 TokenCounter）；不做跨轮缓存。

#### SDK 用法

```python
from apexpilot.agentkit import (
    ContextAssembler, ContextBudget, Layer, Priority, PromptLibrary, DictTemplateSource,
)

library = PromptLibrary(DictTemplateSource({"persona": "你是 {role}，回答简洁。"}))
assembler = ContextAssembler(
    ContextBudget(max_tokens=8000, reserve_output=2000),   # 留 2000 给输出
    # tool_rank=lambda tool: recent_calls[tool["name"]],   # 有调用频率就传进来
)

ctx = assembler.build([
    Layer("system", Priority.P0, messages=(library.system("persona", role="审稿人"),)),
    Layer("user", Priority.P0, messages=(Message.user(question),)),
    Layer("tools", Priority.P1, tools=tuple(tool_schemas)),
    Layer("memory:profile", Priority.P2, messages=(Message.system(recalled),), score=0.9),
    Layer("knowledge:doc-1", Priority.P2, messages=(Message.system(chunk),), score=0.4),
    Layer("history", Priority.P3, messages=history),       # 已经是压过的历史
])

ctx.messages        # 已按语义顺序排好，可直接发
ctx.tools
print(ctx.explain())   # 台账：谁被留、谁被丢、丢了几条
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# 宽松预算：一条不丢
curl -s -X POST localhost:8000/context/assemble -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"budget":2000,"turns":12,"knowledge":2,"tools":3}'
# => {"tokens":...,"dropped":[],"explain":"..."}

# 收紧到 220：低分的知识片段整条丢，P0 一条不少
curl -s -X POST localhost:8000/context/assemble -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"budget":220,"turns":12,"knowledge":2,"tools":3}'
# => {"dropped":["knowledge:0","knowledge:1","history"], "tokens":<=available}

# 预算压到 P0 以下：400 + context_overflow（配置问题，不是 500）
curl -s -X POST localhost:8000/context/assemble -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"budget":50,"reserve_output":45}'
# => {"error":{"code":"context_overflow","message":"不可丢的段（system、user）需要 28 tok..."}}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `budget` | `number` | 否 | 总预算（含 reserve_output）；demo 下限 50<br>例：`"220"` |
| `reserve_output` | `number` | 否 | 留给模型输出的 token，不能被输入吃掉<br>例：`"0"` |
| `turns` | `number` | 否 | 生成多少条历史消息占预算（P3）<br>例：`"12"` |
| `memories` | `number` | 否 | 注入几条记忆（P2，分数高，后丢）<br>例：`"1"` |
| `knowledge` | `number` | 否 | 注入几条知识片段（P2，分数低，先丢）<br>例：`"2"` |
| `tools` | `number` | 否 | 注入几个工具 schema（P1）<br>例：`"3"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `tokens` | `number` | 否 | 实际占用 token（保证 <= available） |
| `available` | `number` | 否 | budget - reserve_output |
| `over_budget` | `boolean` | 否 | 是否超限；超限属组装器缺陷，正常路径恒为 false |
| `dropped` | `array<string>` | 否 | 被丢弃或被裁剪的层名 |
| `explain` | `string` | 否 | 人读台账（逐层：优先级、token、处置、原因） |
| `traces[].action` | `string` | 否 | kept / trimmed / dropped |
| `traces[].priority` | `string` | 否 | P0（不可丢）/ P1（工具）/ P2（召回）/ P3（历史） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `context_overflow` | 不可丢的段（P0）自己就超过预算，属配置问题 | 提交 {"budget": 50, "reserve_output": 45} |
| `template_not_found` | 模板库里没有这个 id，或内容为空 | PromptLibrary(...).get("不存在的 id") |
| `template_source_unavailable` | 模板源本身不可用（连不上、权限不足），与"没这个模板"分开 | TemplateSource.get 抛异常 |

相关：`agentkit.compress`、`memory.recall`、`knowledge.search`
