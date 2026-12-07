<!-- 本文件由 workbench/scripts/gen-docs.mjs 从 workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# knowledge

共 3 项：可用 3。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [文档入库](#knowledgeingest) | 可用 | 把一篇纯文本按选定策略切块、嵌入、写入知识库；同 doc_id 是整体替换而非追加。 |
| [知识库检索](#knowledgesearch) | 可用 | 先用向量粗召回一批候选，再按选定策略重排，返回带溯源信息的前几条。 |
| [知识库概况](#knowledgestats) | 可用 | 查看文档数、块数、向量数、维度、当前默认策略，以及每篇文档切了多少块。 |

---

<a id="knowledgeingest"></a>

### 文档入库

- 标识：`knowledge.ingest`
- 状态：**可用**

**是什么。** 把一篇纯文本按选定策略切块、嵌入、写入知识库；同 doc_id 是整体替换而非追加。

**解决什么。** 切分是检索质量的第一道杠杆，也是最容易被当成小事的一步。切成什么形状，直接决定后面能不能搜到——被从句子中间劈开的片段，嵌入再准也不像原意。所以面板把三套策略摆在明面上，同一篇文章换策略切一次，块数与边界差异直接可见。

**不做什么。** 不做 PDF/Word/HTML 解析（属宿主，SDK 收 str）；不做块级增量更新（切分策略一换块 id 就变，稳定的增量需要一个不会变的分块标识）；不自动清理已删除的 doc_id（那是 delete 的职责）。

#### SDK 用法

```python
import asyncio

from apexpilot.adapters.embedding import HashingEmbedding
from apexpilot.adapters.vector import MemoryVectorStore
from apexpilot.modules.knowledge import Document, KnowledgeBase, MemoryChunkStore

kb = KnowledgeBase(
    embeddings=HashingEmbedding(dim=256),
    vectors=MemoryVectorStore(),
    chunks=MemoryChunkStore(),
)

result = asyncio.run(
    kb.ingest(
        Document(
            doc_id="guide",
            title="模型网关指南",
            text="## 配额\n配额按 token 计数。\n\n## 路由\n路由表把名字映射到 provider。",
        )
    )
)
print(result.doc_id, result.chunks, result.dimension)  # guide 2 256
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/knowledge/ingest \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"doc_id":"test-doc","title":"测试","text":"第一段。\n\n第二段。","chunker":"structure"}'
# => {"doc_id":"test-doc","chunks":2,"dimension":256,"chunker":"structure"}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `doc_id` | `string` | 是 | 文档唯一标识。重复入库同一个 doc_id 会整体替换旧块（不是追加）<br>例：`"my-doc"` |
| `title` | `string` | 否 | 文档标题，会写进每个块的 meta，检索结果里用来标明出处<br>例：`"模型网关指南"` |
| `text` | `text` | 是 | 正文纯文本。段落之间用空行分隔，Markdown 标题会被记进块的 heading<br>例：`"## 配额\n配额按 token 计数。\n\n## 路由\n路由表把名字映射到 provider。\n"` |
| `chunker` | `enum(structure\|fixed\|paragraph)` | 否 | 切分策略。structure 按段落/标题切（默认）；fixed 按固定长度硬切；paragraph 只按段落切、超长不切<br>例：`"structure"` |
| `max_chars` | `integer` | 否 | 单块最大字符数。太小会把句子切碎，太大则一块塞进多个主题<br>例：`800` |
| `overlap` | `integer` | 否 | 相邻窗口的重叠字符数，必须小于 max_chars<br>例：`100` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `chunks` | `integer` | 否 | 切出的块数。同一文档换策略后数字会变，这是最直观的对比 |
| `dimension` | `integer` | 否 | 向量维度 |
| `chunker` | `string` | 否 | 实际使用的切分策略 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_400` | doc_id 或 text 为空 | 留空 doc_id 后运行 |
| `chunking_invalid` | 切分参数非法（overlap 不小于 max_chars） | 把 max_chars 改成 10、overlap 改成 10 |

相关：`knowledge.search`、`knowledge.stats`

<a id="knowledgesearch"></a>

### 知识库检索

- 标识：`knowledge.search`
- 状态：**可用**

**是什么。** 先用向量粗召回一批候选，再按选定策略重排，返回带溯源信息的前几条。

**解决什么。** 检索质量由两件事决定——召回得够全、排序对得准。面板上把重排策略从 keyword 换成 none，同一查询的分数会从「向量+字面融合分」变回「纯向量分」，能直接看出重排在做什么，而不是只换了个名字。

**不做什么。** 不做多路召回融合（BM25+向量并查，需要索引与打分归一化）；不做查询改写（那要模型，且会掩盖检索本身的问题）；不返回未命中时的兜底内容（宁可空，不可给不相关的）。

#### SDK 用法

```python
import asyncio

from apexpilot.adapters.embedding import HashingEmbedding
from apexpilot.adapters.vector import MemoryVectorStore
from apexpilot.modules.knowledge import Document, KnowledgeBase, MemoryChunkStore

kb = KnowledgeBase(
    embeddings=HashingEmbedding(dim=256),
    vectors=MemoryVectorStore(),
    chunks=MemoryChunkStore(),
)

async def main() -> None:
    await kb.ingest(
        Document(
            doc_id="guide",
            title="模型网关指南",
            text="## 配额\n配额按 token 计数，窗口与累计两档同时生效。\n\n## 路由\n路由表把名字映射到 provider。",
        )
    )
    hits = await kb.search("配额怎么算", top_k=2)
    for hit in hits:
        print(round(hit.score, 3), hit.chunk.chunk_id, hit.chunk.meta.get("heading"))


asyncio.run(main())
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/knowledge/search \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"query":"配额怎么算","top_k":3,"reranker":"keyword"}'
# => {"query":"...","reranker":"keyword","hits":[{"chunk_id":"apex-model-gateway#1",
#     "score":0.70,"vector_score":0.51,"rerank_score":1.0,"heading":"配额",...}]}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `query` | `string` | 是 | 查询文本。空字符串会被拒绝（空查询多半是调用方拼参数的 bug）<br>例：`"GPT-4o"` |
| `top_k` | `integer` | 否 | 返回条数。粗召回集合会自动放大到 top_k×4，留出重排筛选的余地<br>例：`3` |
| `reranker` | `enum(keyword\|none)` | 否 | 重排策略。keyword 融合向量分与字面重叠（默认）；none 只用向量分<br>例：`"keyword"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `hits[].chunk_id` | `string` | 否 | 形如 doc#0，可直接回查原文那一段 |
| `hits[].title` | `string` | 否 | 文档标题 |
| `hits[].heading` | `string` | 否 | 所在小节标题；段落没有 Markdown 标题时为 null |
| `hits[].text` | `string` | 否 | 块的完整原文 |
| `hits[].score` | `float` | 否 | 最终排序分（大者优先） |
| `hits[].vector_score` | `float` | 否 | 向量相似度，重排前 |
| `hits[].rerank_score` | `float` | 否 | 重排分；reranker=none 时为 null |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `empty_query` | 查询为空 | query 只填空格后运行 |
| `HTTP_401` | 未携带凭证 | 清掉登录态后运行 |

相关：`knowledge.ingest`、`knowledge.stats`

<a id="knowledgestats"></a>

### 知识库概况

- 标识：`knowledge.stats`
- 状态：**可用**

**是什么。** 查看文档数、块数、向量数、维度、当前默认策略，以及每篇文档切了多少块。

**解决什么。** 最关键的是 chunks 与 vectors 是否相等。入库是「先写块再写向量」，中途失败就会留下孤儿向量（检索命中、取不出原文）——这种数据不报错、只在引用里表现为空白，靠这个数字才能发现。

**不做什么。** 不做索引重建（换嵌入模型要换 backend 实例，不是在这里点一下）；不做文档内容预览（那会把大段文本塞进面板）；不做历史趋势（需要时序库）。

#### SDK 用法

```python
from apexpilot.adapters.embedding import HashingEmbedding
from apexpilot.adapters.vector import MemoryVectorStore
from apexpilot.modules.knowledge import KnowledgeBase, MemoryChunkStore

kb = KnowledgeBase(
    embeddings=HashingEmbedding(dim=256),
    vectors=MemoryVectorStore(),
    chunks=MemoryChunkStore(),
)

stats = kb.stats()
print(stats.documents, stats.chunks, stats.vectors, stats.consistent)
# 0 0 0 True（空库）
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s localhost:8000/knowledge/stats -H "authorization: Bearer $TOKEN"
# => {"documents":3,"chunks":6,"vectors":6,"consistent":true,
#     "dimension":256,"embedding_model":"hashing-v1-dim256-n2",...}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `token` | `string` | 否 | 留空用试验台登录态<br>例：`"（留空，用登录态）"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `documents` | `integer` | 否 | 已入库文档数 |
| `chunks` | `integer` | 否 | 总块数 |
| `vectors` | `integer` | 否 | 向量库条数 |
| `consistent` | `boolean` | 否 | chunks 是否等于 vectors。false 说明有过中途失败，存在孤儿数据 |
| `dimension` | `integer` | 否 | 向量维度 |
| `embedding_model` | `string` | 否 | 嵌入模型标识。换过模型就该整库重建 |
| `docs` | `array<object>` | 否 | 每篇文档的 doc_id / title / 块数 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_401` | 未携带凭证 | 清掉登录态后运行 |

相关：`knowledge.ingest`、`knowledge.search`
