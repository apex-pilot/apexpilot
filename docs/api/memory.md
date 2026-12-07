<!-- 本文件由 sdk/workbench/scripts/gen-docs.mjs 从 sdk/workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# memory

共 5 项：可用 5。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [记忆自动抽取](#memoryextract) | 可用 | 把对话轮次交给一次结构化模型调用，抽成候选记忆后按 dedupe_key 合并进记忆库；新值覆盖旧值，旧值进 superseded 链；失败只累加 dropped。 |
| [记忆列表](#memoryitems) | 可用 | 列出某个主体下的记忆，最近的在前。可按 kind 与 key 前缀过滤。 |
| [写入记忆](#memoryput) | 可用 | 往某个主体下写一条记忆。同 scope+kind+key 再次写入是覆盖，version 递增，created_at 保留。 |
| [记忆召回](#memoryrecall) | 可用 | 按语义召回某个主体已记住的内容。响应里的 semantic 字段标明是走了向量，还是降级成了子串匹配。 |
| [记忆 TTL 与跨 scope 检索](#memoryttl) | 可用 | 写入时可给存活时长；到期后 get 返回 None、items 与 recall 都不再返回它，但记录仍在库里，要显式调 purge_expired 才真删。recall 支持一次给多个 scope，合并后统一截断。 |

---

<a id="memoryextract"></a>

### 记忆自动抽取

- 标识：`memory.extract`
- 状态：**可用**

**是什么。** 把对话轮次交给一次结构化模型调用，抽成候选记忆后按 dedupe_key 合并进记忆库；新值覆盖旧值，旧值进 superseded 链；失败只累加 dropped。

**解决什么。** 手动"记住这个"没人会用。自动抽取的价值在于不用用户操作，但它的风险也在于此——它会自己写数据，一旦写错或写重，用户的画像就慢慢失真。所以幂等（同一句话两次不产生两条）与冲突可追溯（旧值不物理删）是硬要求，不是加分项。

**不做什么。** 不做记忆重要性排序或衰减（属宿主策略）；不做跨 scope 合并（不同用户的事实不该互相覆盖）；不做后台常驻队列（那是宿主的调度器）；抽取失败不重试（下一轮会再抽，重试只会放大故障）。

#### SDK 用法

```python
from apexpilot.adapters.memory import InMemoryStore
from apexpilot.modules.memory import ExtractionPolicy, MemoryExtractor, MemoryService

memory = MemoryService(InMemoryStore())
extractor = MemoryExtractor(
    memory,
    model,                                        # 任意 ModelProvider
    policy=ExtractionPolicy(every_turns=6, token_threshold=1500),
)

# 生产路径：每轮对话顺手喂一句，**不 await**——它只做计数，达阈值才排后台任务
extractor.observe(scope, "我在上海，用 UTC+8")

# 想立刻抽（脚本 / 测试 / 面板）：显式 flush
result = await extractor.flush(scope, ["我在上海", "项目用 pytest -q"])
print(result.ok, result.written, result.superseded, result.dropped)
print(extractor.stats())     # dropped 是最该盯的数

# 同一句话再抽一次：items 仍是 1 条，version 仍是 1（幂等）
# 改口之后：version 递增，旧值进 meta["superseded"]
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# demo 里「模型抽到了什么」由 facts 指定（真模型不会乖乖配合造场景）
curl -s -X POST localhost:8000/memory/extract -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"turns":["我在上海"],"facts":[{"key":"user.timezone","value":"Asia/Shanghai"}]}'
# => {"ok":true,"written":["fact:user.timezone"],
#     "items":[{"key":"fact:user.timezone","value":"Asia/Shanghai","version":1,"superseded":[]}]}

# 同一句话再抽一次 → skipped=1，version 仍是 1
# 换成 UTC 再抽 → version=2，superseded 里留着 Asia/Shanghai

# 模型挂掉：HTTP 仍是 200，只是 dropped 增长
curl -s -X POST localhost:8000/memory/extract -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"turns":["x"],"facts":[{"key":"k","value":"v"}],"fail":true}'
# => {"ok":false,"dropped":1,"error":"ModelTimeoutError: ...","items":[]}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `turns` | `array<string>` | 是 | 要抽取的对话轮次<br>例：`"[\"我在上海\", \"项目用 pytest -q\"]"` |
| `facts` | `array<object>` | 否 | demo 专用——指定「模型抽到了什么」；真实宿主这一步是模型输出<br>例：`"[{\"key\":\"user.timezone\",\"value\":\"Asia/Shanghai\"}]"` |
| `fail` | `boolean` | 否 | 让抽取模型故意失败，用来验证「不拖垮主链路」<br>例：`"false"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `ok` | `boolean` | 否 | 抽取是否成功；false 时接口仍返回 200（错误只体现在这里） |
| `written` | `array<string>` | 否 | 本次写入/更新的记忆 key |
| `skipped` | `number` | 否 | 内容与已有记忆相同而跳过（幂等）的条数 |
| `superseded` | `number` | 否 | 覆盖了旧值的条数 |
| `dropped` | `number` | 否 | 因校验失败或存储失败丢弃的条数 |
| `items[].version` | `number` | 否 | 记忆版本号；幂等命中时不变 |
| `items[].superseded` | `array<object>` | 否 | 旧值链（value / version / at / superseded_by），不物理删 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `memory_invalid` | turns 为空、facts 不是数组、scope 非法 | 提交 {"turns": []} |
| `structured_output_invalid` | 模型输出不符合 facts schema 且修复次数用尽（体现在 ok=false 与 last_error） | 把 fail 设为 false 但让模型返回非 JSON |

相关：`memory.put`、`memory.items`、`memory.recall`

<a id="memoryitems"></a>

### 记忆列表

- 标识：`memory.items`
- 状态：**可用**

**是什么。** 列出某个主体下的记忆，最近的在前。可按 kind 与 key 前缀过滤。

**解决什么。** 这是「精确原语」那一条路——取配置、取摘要、确认某个 key 到底存了什么，都不该走向量。用语义检索去取一条确定的 key 是绕远路，而且可能取回语义相近的错条目。面板默认查 user/alice，和「召回」面板默认的查询词对比着看：同一批数据，两种取法。

**不做什么。** 不做全文管理界面（只列 key 与 value，不做编辑器）；不做跨 scope 汇总（那需要一个额外的统计接口，而不是把 list 变成聚合）；不做删除（删除是独立端点，避免误触）。

#### SDK 用法

```python
from apexpilot.adapters.memory import InMemoryStore
from apexpilot.kernel import MemoryScope
from apexpilot.modules.memory import MemoryService

svc = MemoryService(InMemoryStore())
alice = MemoryScope("user", "alice")

items = svc.items(alice, kind="preference")
for item in items:
    print(item.kind, item.key, item.value, item.version)
# preference lang {'v': 'python'} 2
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s "localhost:8000/memory/items?scope_type=user&scope_id=alice&kind=preference" \
  -H "authorization: Bearer $TOKEN"
# => {"scope_type":"user","scope_id":"alice","count":1,"items":[...]}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `scope_type` | `enum(app\|tenant\|user\|thread)` | 是 | 分域类型<br>例：`"user"` |
| `scope_id` | `string` | 是 | 具体实体 id<br>例：`"alice"` |
| `kind` | `string` | 否 | 只看某一分类<br>例：`"preference"` |
| `prefix` | `string` | 否 | key 前缀过滤。% 和 _ 是字面字符，不是通配符<br>例：`"lang"` |
| `limit` | `integer` | 否 | 最多返回几条，默认 50 |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `count` | `integer` | 否 | 本次返回条数 |
| `items` | `array<object>` | 否 | 每条记忆的 kind / key / value / text / version / updated_at |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_400` | scope_type 或 scope_id 缺失 | 清空 scope_id 后运行 |

相关：`memory.put`、`memory.recall`

<a id="memoryput"></a>

### 写入记忆

- 标识：`memory.put`
- 状态：**可用**

**是什么。** 往某个主体下写一条记忆。同 scope+kind+key 再次写入是覆盖，version 递增，created_at 保留。

**解决什么。** 记忆的本质是「同一件事有了新说法」——用户改了口，旧说法就该被顶掉。所以写入语义必须是覆盖而不是追加：追加会让系统同时记着「用户住杭州」和「用户住上海」，之后每次召回都靠分数猜哪个是对的，而分数永远不可靠。面板把 version 显式打出来，就是为了让「覆盖」这件事看得见。

**不做什么。** 不做自动抽取（要 LLM，且失败是静默的——记错了没人报错，直到几天后 Agent 自信地说出过时结论）；不做记忆合并（「住杭州」和「搬到上海」合并成哪条是业务判断）；不做 TTL **自动**淘汰（过期条目由 memory.ttl 的 purge_expired 显式清理，不在读取时顺带删——那会让人排查时对不上帐）。

#### SDK 用法

```python
import asyncio
from apexpilot.adapters.memory import InMemoryStore
from apexpilot.kernel import MemoryScope
from apexpilot.modules.memory import MemoryService

svc = MemoryService(InMemoryStore())
alice = MemoryScope("user", "alice")

entry = asyncio.run(svc.put(
    alice, "preference", "lang", {"v": "python"}, text="用户偏好用 Python",
))
print(entry.version)  # 1

entry = asyncio.run(svc.put(
    alice, "preference", "lang", {"v": "rust"}, text="用户改用 Rust",
))
print(entry.version)  # 2（覆盖，不是新增一条）
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/memory/put -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"scope_type":"user","scope_id":"alice","kind":"preference",
       "key":"lang","value":{"v":"python"},"text":"用户偏好用 Python"}'
# => {"scope_type":"user","scope_id":"alice","kind":"preference",
#     "key":"lang","version":1,"updated_at":"..."}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `scope_type` | `enum(app\|tenant\|user\|thread)` | 是 | 分域类型。同一件事按什么主体隔离——企业应用用 app/user，多租户平台加 tenant<br>例：`"user"` |
| `scope_id` | `string` | 是 | 具体实体 id（app_id / tenant_id / user_id / thread_id）<br>例：`"alice"` |
| `kind` | `string` | 是 | 分类，如 fact / preference / summary。召回时可按它过滤<br>例：`"preference"` |
| `key` | `string` | 是 | 该 scope+kind 内唯一的键。重复即覆盖<br>例：`"lang"` |
| `value_json` | `text` | 是 | 记忆内容的 JSON 文本。不可解析会直接 400，不会先写一半<br>例：`"{\"v\": \"python\"}"` |
| `text` | `string` | 否 | 供语义召回的句子。不给则这条只能精确取回，搜不到<br>例：`"用户偏好用 Python"` |
| `expected_version` | `integer` | 否 | 乐观锁。只在这条记忆当前版本等于它时才写，不符返回 400 memory_stale |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `version` | `integer` | 否 | 写入后的版本号。首次为 1，每次覆盖 +1 |
| `updated_at` | `string` | 否 | 更新时间（UTC ISO 8601） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_400` | scope_type / scope_id / kind / key / value 缺失或非法 | 把 scope_type 改成 galaxy 后运行 |
| `HTTP_400` | value_json 不是合法 JSON | 把 value_json 改成 {不是 json} 后运行 |
| `HTTP_400` | 版本冲突（memory_stale） | 填一个过期的 expected_version |

相关：`memory.items`、`memory.recall`、`memory.ttl`

<a id="memoryrecall"></a>

### 记忆召回

- 标识：`memory.recall`
- 状态：**可用**

**是什么。** 按语义召回某个主体已记住的内容。响应里的 semantic 字段标明是走了向量，还是降级成了子串匹配。

**解决什么。** 这是「语义原语」那一条路，补的是精确取回做不到的事——你记得「用户提过他讨厌某个框架」，但不记得 key 叫什么。关键约束在这里：向量库是平铺的、不认主体，所以召回必须按 scope 过滤后再截断，否则多租户下会把隔壁主体的相似记忆捞出来，那不是精度问题，是串数据。面板上把 scope_id 从 alice 改成 bob 就能看到同一个查询词返回不同条目。

**不做什么。** 不做跨 scope 检索（「从所有人的记忆里找」没有合理的权限模型）；不做记忆改写（把召回结果喂回模型让它总结属于调用方的事）；不做阈值参数（余弦 ≤ 0 直接丢弃，更细的阈值留给调用方）。

#### SDK 用法

```python
import asyncio
from apexpilot.adapters.embedding import HashingEmbedding
from apexpilot.adapters.memory import InMemoryStore
from apexpilot.adapters.vector import MemoryVectorStore
from apexpilot.kernel import MemoryScope
from apexpilot.modules.memory import MemoryService

svc = MemoryService(
    InMemoryStore(),
    embeddings=HashingEmbedding(dim=256),
    vectors=MemoryVectorStore(),
)
alice = MemoryScope("user", "alice")
asyncio.run(svc.put(alice, "preference", "lang", {"v": "python"}, text="用户偏好用 Python"))

hits = asyncio.run(svc.recall("Python", alice, top_k=3))
for hit in hits:
    print(hit.entry.key, round(hit.score, 4))
# lang 0.7385

# 不注入 embeddings 时自动降级：子串匹配，score 恒为 1.0
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/memory/recall -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"scope_type":"user","scope_id":"alice","query":"Python","top_k":3}'
# => {"query":"Python","semantic":true,
#     "hits":[{"kind":"preference","key":"lang","value":{"v":"python"},
#              "text":"用户偏好用 Python","score":0.738549}]}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `scope_type` | `enum(app\|tenant\|user\|thread)` | 是 | 分域类型<br>例：`"user"` |
| `scope_id` | `string` | 是 | 具体实体 id。换成 bob 能看到「同一个查询词、不同主体、不同结果」<br>例：`"alice"` |
| `query` | `text` | 是 | 要回忆的内容。留空会 400——空查询等于召回任意条目，那不是检索<br>例：`"Python"` |
| `kind` | `string` | 否 | 只在这一分类里召回<br>例：`"preference"` |
| `top_k` | `integer` | 否 | 最多返回几条，默认 5。实际会多取 3 倍再按 scope 过滤后截断 |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `semantic` | `boolean` | 否 | true 走向量召回；false 表示没注入嵌入模型，已降级为子串匹配 |
| `hits` | `array<object>` | 否 | 命中的记忆，含 kind / key / value / text / score（余弦相似度） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_400` | query 为空 | 清空 query 后运行 |
| `HTTP_400` | scope_type 或 scope_id 缺失 | 清空 scope_id 后运行 |

相关：`memory.put`、`memory.items`、`knowledge.search`

<a id="memoryttl"></a>

### 记忆 TTL 与跨 scope 检索

- 标识：`memory.ttl`
- 状态：**可用**

**是什么。** 写入时可给存活时长；到期后 get 返回 None、items 与 recall 都不再返回它，但记录仍在库里，要显式调 purge_expired 才真删。recall 支持一次给多个 scope，合并后统一截断。

**解决什么。** 记忆不设 TTL 会无限膨胀；不能跨 scope 检索就只能按主体孤立查。两者都是长期运行的必备而非增强。「不可见」与「已删除」分开，是因为一次读取顺带删数据会让人排查时对不上账。

**不做什么。** 不在读取时自动清理（删除是写操作，该由宿主定时任务显式调）；不做全局枚举清理（MemoryStore 协议不提供全量列举，必须告诉它清哪些 scope）；不做记忆衰减/打分淘汰（那是产品策略）。

#### SDK 用法

```python
from apexpilot.adapters.memory import InMemoryStore
from apexpilot.kernel import MemoryScope
from apexpilot.modules.memory import MemoryService

svc = MemoryService(InMemoryStore())
alice = MemoryScope("user", "alice")
thread = MemoryScope("thread", "t-1")

await svc.put(alice, "tmp", "draft", {"v": 1}, ttl=3600)   # 1 小时后过期
await svc.put(alice, "pref", "tone", {"v": "简洁"}, text="回答要简洁")

# 跨 scope 召回：各 scope 分别召回，合并后统一按分数截断
hits = await svc.recall("简洁", [alice, thread], top_k=5)

svc.purge_expired([alice, thread])   # 物理删除过期条目，返回条数
```

#### HTTP 用法

```bash
TTL 是 PUT 的可选字段（POST /memory/put 加 ttl 秒数）；purge_expired 没有对应端点，应由宿主的定时任务在内部调用——把它做成 HTTP 端点等于把删除权交给外部。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `ttl` | `number` | 否 | 存活时长（秒或 timedelta）。必须为正数；0/负数会让条目一写入就过期<br>例：`"3600"` |
| `scope` | `object\|array<object>` | 是 | 单个 MemoryScope 或一组。给一组时合并召回 |
| `top_k` | `integer` | 否 | 返回条数上限（跨 scope 时是**全局**上限，不是每个 scope 各取） |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `expires_at` | `string` | 否 | 过期时刻（UTC ISO 8601）；null 表示永不过期 |
| `purged` | `integer` | 否 | purge_expired 删除的条数 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `MEMORY_ERROR` | ttl 必须为正数 / 不能是布尔值 | put(ttl=0) 或 put(ttl=True) |
| `MEMORY_ERROR` | scope 不能为空序列 | recall(q, []) |
| `MEMORY_INVALID_ERROR` | expires_at 必须是 datetime 或 None | 构造 MemoryEntry 时传字符串 |

相关：`memory.put`、`memory.recall`、`memory.items`
