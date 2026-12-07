<!-- 本文件由 workbench/scripts/gen-docs.mjs 从 workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# memory

共 3 项：可用 3。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [记忆列表](#memoryitems) | 可用 | 列出某个主体下的记忆，最近的在前。可按 kind 与 key 前缀过滤。 |
| [写入记忆](#memoryput) | 可用 | 往某个主体下写一条记忆。同 scope+kind+key 再次写入是覆盖，version 递增，created_at 保留。 |
| [记忆召回](#memoryrecall) | 可用 | 按语义召回某个主体已记住的内容。响应里的 semantic 字段标明是走了向量，还是降级成了子串匹配。 |

---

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

**不做什么。** 不做自动抽取（要 LLM，且失败是静默的——记错了没人报错，直到几天后 Agent 自信地说出过时结论）；不做记忆合并（「住杭州」和「搬到上海」合并成哪条是业务判断）；不做 TTL 自动淘汰（那是产品策略不是框架能力）。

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

相关：`memory.items`、`memory.recall`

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
