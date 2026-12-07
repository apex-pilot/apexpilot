# 07 知识与记忆

## 本章目标

让 agent 知道三件它现在不知道的事：

| 它需要知道 | 从哪来 | 用什么 |
|---|---|---|
| 客户的运维手册写了什么 | 文档（比对话窗口大几个数量级） | `KnowledgeBase` |
| 这个客户的环境有什么特点 | 事实（跨会话，与本次对话无关） | `MemoryService` |
| 这次对话前面说了什么 | 历史（本会话，要顺序） | 第 8 章的 `ChatService` |

三者不能互相替代——混用的后果在 7.6 写清楚了。

**本章结束你有**：能查手册、记得住客户环境、长对话不爆窗口的助手。

---

## 7.1 知识库：让模型读手册

建 `opspilot/modules/knowledge.py`：

```python
"""客户的运维手册：切分 → 嵌入 → 存入，检索时按相关度取回原文。"""

from __future__ import annotations

from apexpilot.adapters.embedding import HashingEmbedding
from apexpilot.adapters.vector import MemoryVectorStore
from apexpilot.modules.knowledge import Document, KnowledgeBase, MemoryChunkStore


def build_knowledge() -> KnowledgeBase:
    return KnowledgeBase(
        embeddings=HashingEmbedding(dim=256),   # 换成真嵌入时这一行是唯一改动
        vectors=MemoryVectorStore(),
        chunks=MemoryChunkStore(),
    )
```

三个注入分别负责：**怎么把文字变向量**、**向量存哪**、**块原文存哪**。上面三个是零依赖实现，
用来跑通流程；生产上把 embedding 换成真的（会走网络）、两个 store 换成数据库实现，上层不动。

入库与检索：

```python
MANUAL = """## 磁盘满
先确认是日志还是数据盘。日志超过 80% 时执行 logrotate，数据盘需要扩容或清理归档。
不要直接 rm 正在写入的文件，会释放不出空间。

## 内存溢出
看 OOM 前后十分钟的 GC 日志与堆快照。优先回滚最近一次发布。

## 连接池耗尽
检查是否有慢查询占住连接，以及应用侧是否漏了 close。
"""

result = await kb.ingest(Document(doc_id="runbook", title="运维手册", text=MANUAL))
print(result.doc_id, result.chunks)     # runbook 3

for hit in await kb.search("磁盘满了怎么办", top_k=2):
    print(round(hit.score, 3), hit.chunk.meta.get("heading"), hit.chunk.text[:30])
```

真实输出：

```
runbook 3
0.231 磁盘满 ## 磁盘满\n先确认是日志还是数据盘。日志超过 80% ...
0.0   内存溢出 ## 内存溢出\n看 OOM 前后十分钟的 GC 日志与堆...
```

注意到第二条的 `0.0` 了吗？**它也被返回了**。`search` 取 `top_k` 条就返回，不按分数过滤——
要不要过滤是你的判断。生产上通常设一个 `min_score`，否则模型会拿到一批不相关的段落，
然后自信地把它们拼进答案。

三条使用规则：

- **同一 `doc_id` 重入是整体替换**，不是追加。版本更新直接重跑 `ingest`；
- `max_chars=800` / `overlap=100` 是默认值，**切分是检索质量的第一道杠杆**——被从句子中间
  劈开的片段，嵌入再准也不像原意。先换两三次参数看块边界再定；
- 只收 `str`。PDF / Word / HTML 解析是宿主的事（表格、扫描件、正文抽取质量差别很大）。

## 7.2 检索结果怎么用

两种接法，别混：

**① 当上下文注入**（你控得住格式，适合标准问答）

```python
hits = await kb.search(question, top_k=3)
if hits:
    context = "\n\n".join(hit.chunk.text for hit in hits)
    prompt = f"仅根据下列资料回答，资料里没有就说不知道。\n\n资料：\n{context}\n\n问题：{question}"
```

「资料里没有就说不知道」这句不能省。没有它，模型会用常识补空，而运维场景里补出来的
常识往往是错的。

**② 当工具给模型**（模型自己决定搜不搜、搜几次，适合探索型排查）

```python
from apexpilot.agentkit.tool import tool


@tool(id="module:ops.search_manual")
async def search_manual(query: str) -> dict:
    """在运维手册里检索处理步骤。

    Args:
        query: 故障现象，如「磁盘满」
    """
    hits = await kb.search(query, top_k=3)
    return {
        "hits": [
            {"text": h.chunk.text, "source": h.chunk.meta.get("doc_id")}
            for h in hits
        ]
    }
```

工具方式记得把 `source` 一起返回——回答不带出处的话，值班的人没法核对，也就不会信。

## 7.3 记忆：跨会话的事实

`MemoryScope` 决定「这条记忆属于谁」：

```python
from apexpilot.kernel.memory import MemoryScope

MemoryScope("tenant", "acme")          # 整个客户的环境事实
MemoryScope("user", "alice")           # 某个人的偏好
MemoryScope("app", app.ctx.app_id)     # 这个应用实例的全局设定
MemoryScope("thread", "conv-123")      # 单次会话（第 8 章）
```

主键是 `(scope.type, scope.id, kind, key)`。**用 `MemoryScope` 而不是裸 `tenant_id`**，
否则每个模块各写一套分域，最后对不上。

```python
from apexpilot.adapters.memory import InMemoryStore
from apexpilot.modules.memory import MemoryService

memory = MemoryService(InMemoryStore())

scope = MemoryScope("tenant", "acme")
await memory.put(scope, kind="env_fact", key="peak_hours", value="每天 20:00-22:00 是高峰")
await memory.put(scope, kind="env_fact", key="db_version", value="PostgreSQL 15.4")
```

`put` / `recall` 是 **async**，`items` 是**同步**的：

```python
await memory.recall("高峰", scope, top_k=2)      # ✓ async
memory.items(scope)                              # ✓ 同步，不加 await
await memory.items(scope)                        # ✗ TypeError: object tuple can't be used in 'await' expression
```

这个不一致会让人卡一分钟——`items` 只是读本地字典/列表，不需要 await。

### 一个必须知道的行为：默认没有语义

没注入 `embeddings` / `vectors` 时，`recall` 退化成**整句子串匹配**：query 必须原样出现在
`value` 里。真实对照：

```python
await memory.recall("什么时候是高峰", scope)     # () ← 整句找不到
await memory.recall("高峰", scope)               # [('peak_hours', '每天 20:00-22:00 是高峰')]
```

不是 bug，是刻意的降级：「没有嵌入模型」是合法配置（本地小工具常常不要语义），但**不能假装
有**。要语义召回就注入：

```python
memory = MemoryService(
    InMemoryStore(),
    embeddings=HashingEmbedding(dim=256),
    vectors=MemoryVectorStore(),
)
```

注意 `embeddings` 与 `vectors` **必须同时给或同时省**——只给一个会直接 `MemoryError`，
因为「算了向量没地方存」和「存了向量算不出来」都没意义。

## 7.4 记忆怎么用：给工具，还是自己注入

| 方式 | 怎么写 | 优点 | 代价 |
|---|---|---|---|
| A 给 Agent 工具 | `make_tools(memory)` 生成 remember / recall | 模型自己判断记不记；成本只在需要时发生 | 依赖模型自觉 |
| B 宿主注入 | 调用前 `recall` 拼进 `instructions` | 确定性，每轮都有 | 每轮一次召回 |

```python
from apexpilot.modules.memory import make_tools

agent = Agent(..., tools=(*make_tools(memory),))
```

B 的写法有个细节：**拼进 `instructions`，不要插一条 system 消息**，而且值用 `json.dumps`：

```python
import json

hits = await memory.recall(question, scope, top_k=3)
base = "你是运维助手。"
if hits:
    facts = "\n".join(
        f"- {h.entry.key}: {json.dumps(h.entry.value, ensure_ascii=False)}" for h in hits
    )
    instructions = f"{base}\n\n关于当前客户的已知事实：\n{facts}"
```

为什么是 `json.dumps` 而不是 f-string：后者会得到 Python repr（单引号、`True`/`None`），
模型对这种非标准 JSON 的解析明显更不稳。

A 的关键是**不做自动抽取**：自动抽取每轮多一次模型调用，而且错了是静默的——直到几天后
agent 很自信地说出过时结论才发现，还没法审计。做成工具，「记不记」由模型当场判断。

## 7.5 长对话：压缩 + 按需召回

知识库和记忆解决「外部知识」，这一节解决「本次对话太长」。

```python
from apexpilot.agentkit import Agent, MemoryPolicy

agent = Agent(
    ...,
    memory=MemoryPolicy(
        max_history_messages=6,     # 窗口里最多留几条
        summarize=True,             # 压缩开关，默认 False
        summarize_threshold=10,     # 超过这个条数才压
        summarize_keep_recent=6,    # 最近几条原样保留，不参与压缩
    ),
)
```

四个参数里最容易漏的是 **`summarize=True`**：`MemoryPolicy` 默认**不压缩**，只按
`max_history_messages` 截断。想要「压成摘要」必须显式打开——这个默认值是刻意的，
压缩要花一次模型调用，不能因为配了个数字就悄悄开始花钱。

窗口策略是**自动**的：超过阈值时把早期消息压成摘要，摘要缓存按「被压掉那段的指纹」命中，
所以长对话不会每轮都多花一次模型调用。

压缩是有损的。某几句被压掉、而当前这轮正好需要，用检索式注入捞回来：

```python
from apexpilot.agentkit import recall_relevant

result = recall_relevant(
    history, query=user_text,
    top_k=3, min_score=0.2, max_chars=600, keep_recent=6,
)
if result.message is not None:
    history = (*history[:1], result.message, *history[1:])   # 摘要之后、最近消息之前
```

它**不改** `history`，只返回一条可直接插入的 `Message`——插在哪由你决定。两个默认值是有意的：
放不下的片段**整条跳过**而不是截断（半句话比没有更误导），最近 `keep_recent` 条不参与检索
（已在窗口里，避免重复）。

## 7.6 三者分工，别混

| 信息 | 放哪 | 为什么 |
|---|---|---|
| 手册、规范、历史工单 | 知识库 | 量大、变动少、要引用原文 |
| 客户环境特点、偏好 | 记忆 | 跨会话、与本次对话无关 |
| 这次对话说了什么 | 会话历史（第 8 章） | 要顺序、要完整 |

**最常见的错是把记忆当会话历史用**：从记忆里召回几条拼成 context，结果顺序乱了、
user/assistant 的角色边界也没了。记忆是「事实」，历史是「对话」。

反过来的错也存在：把整本手册塞进 `instructions`。手册有几百页，塞进去既超窗口又贵，
而且模型会开始引用过时的条款——那正是知识库要解决的问题。

## 7.7 现在你的项目能做什么

- 客户手册入库后可检索，回答能带出处；
- 客户环境事实记得住，跨会话有效；
- 长对话自动压缩，关键句能捞回来；
- 三种信息各有归属，不会互相污染。

> 🧪 **可以点着看**：`cd workbench && npm run dev` → 「使用方案」→ **⑥ 长对话：压缩 + 记忆召回、③ RAG + 记忆召回**

## 下一章

现在每次请求都是「一句话进、一句话出」：没有历史，任务断了也不能续。下一章把对话存起来
（`ChatService`），并且给长任务加**检查点**——故障排查跑到一半进程重启，能从断点接着跑。
👉 [08 会话与断点](08-sessions.md)
