<!-- 本文件由 sdk/workbench/scripts/gen-docs.mjs 从 sdk/workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# knowledge

共 6 项：可用 6。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [真语义 embedding（零第三方依赖）](#knowledgeembedding) | 可用 | 走 POST {base_url}/embeddings 的嵌入实现。和 HashingEmbedding 一样满足 EmbeddingProvider 协议，但产出的是**真语义**向量——「模型网关」与「model gateway」在它眼里是相关的。 |
| [混合检索（向量 + BM25，RRF 融合）](#knowledgehybrid) | 可用 | 补一条 BM25 关键词召回，与向量路各自排序后用 RRF 只合并**名次**得出最终排序。可选接查询改写器。 |
| [文档入库](#knowledgeingest) | 可用 | 把一篇纯文本按选定策略切块、嵌入、写入知识库；同 doc_id 是整体替换而非追加。 |
| [知识库文档解析](#knowledgeparsers) | 可用 | 把 PDF / Word / HTML / Markdown / 纯文本字节解析成「文本 + 定位信息」的 ParsedDocument，每个块带 locator（页 / 段 / 行 / 标题路径）；四个内置解析器 + DocumentParser 协议，宿主可注册 OCR / 表格等自己的实现。 |
| [知识库检索](#knowledgesearch) | 可用 | 先用向量粗召回一批候选，再按选定策略重排，返回带溯源信息的前几条。 |
| [知识库概况](#knowledgestats) | 可用 | 查看文档数、块数、向量数、维度、当前默认策略，以及每篇文档切了多少块。 |

---

<a id="knowledgeembedding"></a>

### 真语义 embedding（零第三方依赖）

- 标识：`knowledge.embedding`
- 状态：**可用**

**是什么。** 走 POST {base_url}/embeddings 的嵌入实现。和 HashingEmbedding 一样满足 EmbeddingProvider 协议，但产出的是**真语义**向量——「模型网关」与「model gateway」在它眼里是相关的。

**解决什么。** HashingEmbedding 能跑通链路，但没有同义词语义，RAG 在默认配置下只有词面能力，而开源用户装完跑 knowledge 拿到无语义结果会判定「框架是坏的」。这个实现用标准库 urllib 发请求，**零第三方依赖**，守住了 dependencies=[] 这条硬约束。

**不做什么。** 不做本地模型推理（那要 onnx/模型文件，属 extras 且体积大）；不做维度自动探测（VectorStore 需要事先知道维度才能建索引，未传 dim 时按已知模型表推断，查不到就要求显式给）；不支持 HTTP/2 与连接复用（低频调用可忽略，真要高频请注入自己的 transport）。

#### SDK 用法

```python
from apexpilot.adapters.embedding import OpenAICompatEmbedding, HashingEmbedding

emb = OpenAICompatEmbedding(
    api_key="sk-...",
    model="text-embedding-3-small",   # 维度按已知表推断（1536）
)
vectors = await emb.aembed(["模型网关", "model gateway"])
len(vectors[0]) == 1536
emb.is_semantic  # True

# 也可以指向任何 OpenAI 兼容网关（通义、DeepSeek、自建）
emb2 = OpenAICompatEmbedding(
    api_key="...", base_url="https://gw.internal/v1",
    model="bge-m3", dim=1024,
)

# 零配置时仍是词面级，但会如实标注：
HashingEmbedding().is_semantic  # False
```

#### HTTP 用法

```bash
向量化发生在 ingest / search 内部，没有独立端点。宿主换实现只需在创建 KnowledgeBase 时注入；若要对外暴露，建议给 GET /knowledge/config 回显 provider 与 is_semantic，让调用方知道当前是不是语义检索。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `api_key` | `string` | 是 | 供应商密钥。不必是 OpenAI 的，任何兼容该形状的网关都行<br>例：`"sk-xxx"` |
| `model` | `string` | 否 | 模型名。同时用于 model_id 与默认维度查表<br>例：`"text-embedding-3-small"` |
| `base_url` | `string` | 否 | 接口前缀，默认 https://api.openai.com/v1<br>例：`"https://api.openai.com/v1"` |
| `dim` | `integer` | 否 | 向量维度。不传则按已知模型表推断；查不到必须显式给<br>例：`"1536"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `vectors` | `array<array<float>>` | 否 | 与入参**严格等长**的向量序列；条数或维度不符会抛 EmbeddingError |
| `is_semantic` | `boolean` | 否 | 该实现是否具备语义能力（OpenAICompat=True / Hashing=False） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `EMBEDDING_ERROR` | 缺少 api_key / 未知模型且未给 dim | 用 model=mystery-model 且不传 dim |
| `EMBEDDING_ERROR` | 响应条数与入参不符 | 网关少返回一条 |
| `EMBEDDING_ERROR` | 维度不符（期望 N，实际 M） | 换了模型但没改 dim |

相关：`knowledge.search`、`knowledge.hybrid`

<a id="knowledgehybrid"></a>

### 混合检索（向量 + BM25，RRF 融合）

- 标识：`knowledge.hybrid`
- 状态：**可用**

**是什么。** 补一条 BM25 关键词召回，与向量路各自排序后用 RRF 只合并**名次**得出最终排序。可选接查询改写器。

**解决什么。** KnowledgeBase 只有向量一条召回路径，在默认 hash embedding 下只有词面能力——同义改写、缩略语、中英混排都是死角。RRF 只合并名次不合并分数，绕开了「余弦 ~1 与 BM25 ~15 不在一个量纲，加权求和必须调参」这个坑；换 embedding 模型或换向量库实现都不会让融合结果突然跑偏。

**不做什么。** 不做学习型融合（需要标注数据）；不做跨语言改写（需要翻译模型）；不自动调 RRF 的 k；查询改写只给协议 + 一个透传实现——真改写要调模型，用哪个模型、什么提示词是产品决策，不该由框架定。

#### SDK 用法

```python
from apexpilot.adapters.embedding import HashingEmbedding
from apexpilot.adapters.vector import MemoryVectorStore
from apexpilot.modules.knowledge import (
    BM25Index, CallableRewriter, HybridRetriever, MemoryChunkStore,
)

keyword = BM25Index()
for chunk in chunks:
    keyword.add(chunk.chunk_id, chunk.text)

async def rewrite(q):
    return q.replace("网关", "gateway")

retriever = HybridRetriever(
    embeddings=HashingEmbedding(dim=256),
    vectors=MemoryVectorStore(dim=256),
    chunks=MemoryChunkStore(),
    keyword_index=keyword,
    rewriter=CallableRewriter(rewrite),
)
hits = await retriever.search("模型网关", top_k=5)

# RRF 本身是纯函数，可以单独用：
rrf_fuse([["a", "b"], ["b", "a"]], k=60)
```

#### HTTP 用法

```bash
混合检索落在既有检索端点上：POST /knowledge/search 加一个 mode=hybrid 参数即可，不需要新路径。注意 keyword_index 要随 ingest 一起维护，否则关键词通道永远空着。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `query` | `string` | 是 | 查询文本。空查询直接报错——空查询会召回任意条目，那不是检索<br>例：`"模型网关"` |
| `top_k` | `integer` | 否 | 返回条数，默认 5<br>例：`"5"` |
| `candidates` | `integer` | 否 | 每路粗召回条数，融合后再重排到 top_k |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `hits` | `array<SearchHit>` | 否 | 融合后按 RRF 分降序；vector_score 保留中间值便于诊断 |
| `has_keyword_channel` | `boolean` | 否 | 是否真的接上了关键词通道（索引为空时为 false） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_400` | 查询为空 | 把 query 清空后运行 |
| `VALUE_ERROR` | rrf_k 必须为正数 | 构造 HybridRetriever 时传 rrf_k=0 |

相关：`knowledge.search`、`knowledge.embedding`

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

<a id="knowledgeparsers"></a>

### 知识库文档解析

- 标识：`knowledge.parsers`
- 状态：**可用**

**是什么。** 把 PDF / Word / HTML / Markdown / 纯文本字节解析成「文本 + 定位信息」的 ParsedDocument，每个块带 locator（页 / 段 / 行 / 标题路径）；四个内置解析器 + DocumentParser 协议，宿主可注册 OCR / 表格等自己的实现。

**解决什么。** 检索结果要能回到原文才算可溯源——只说「在某篇文档里」等于没有溯源。locator 故意是自由字典：.txt 只有行号，.pdf 只有页号，.docx 只有段落号，硬编公共结构会让每个解析器都填一堆用不上的字段。依赖全部在 extras（apexpilot[parsers]），没装就抛 parser_unavailable，绝不静默返回空——那会让用户以为「这份 PDF 是空的」，而不是「你没装解析器」。

**不做什么。** 不做「什么格式都吃」的幻觉（只带四个内置实现，其余靠宿主注册）；不做 OCR / 表格结构还原；不静默降级为空文本；不让解析器自己拼接分隔符（ParsedDocument.text 必须由 blocks 用空行拼出，否则与 chunker 的段落坐标对不上）。

#### SDK 用法

```python
# runnable: 本片段自包含，test_docs_snippets.py 会真跑一遍
from apexpilot.modules.knowledge.parsers import default_registry

registry = default_registry()
print(registry.extensions())
# ('.docx', '.htm', '.html', '.markdown', '.md', '.pdf', '.txt')

parsed = registry.parse("# 标题\n\n一段正文".encode("utf-8"), filename="guide.md")
print(parsed.parser, len(parsed.blocks))
# text  int
# 每个 block 带 locator（行号 / 标题路径），入库时进 meta["locators"]
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/knowledge/parse -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"filename":"guide.md"}'
# => {"ok":true,"parser":"text","blocks":[{"text":"标题","locator":{"line":1,...}},...]}

# 未知扩展名：明确报错，不静默当纯文本读
curl -s -X POST localhost:8000/knowledge/parse -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"filename":"x.unknown"}'
# => {"ok":false,"error_code":"unsupported_format",...}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `data` | `bytes` | 是 | 文档原始字节 |
| `filename` | `string` | 是 | 文件名（含扩展名），用于选解析器；注册表按扩展名匹配<br>例：`"guide.md"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `text` | `string` | 否 | 由 blocks 用空行拼出的正文（与 chunker 段落坐标对齐） |
| `blocks` | `array<ParsedBlock>` | 否 | 每段文本 + locator（行号 / 页码 / 段落号 / 标题路径） |
| `parser` | `string` | 否 | 实际用的解析器名 |
| `meta` | `object` | 否 | 解析元信息（含 locators 数组，入库时保留） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `parser_unavailable` | 对应格式的 extras 没装（如 apexpilot[parsers]） | 不装 extras 直接解析 .pdf / .docx |
| `unsupported_format` | 没有解析器认领这个扩展名（或文件名里没有扩展名） | registry.parse(data, filename="x.unknown") |
| `empty_block` | ParsedBlock.text 不能为空（空块进库只会污染检索） | 构造 ParsedBlock(text="") |

相关：`knowledge.ingest`、`knowledge.search`、`agentkit.recall`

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
