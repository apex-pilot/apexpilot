<!-- 本文件由 workbench/scripts/gen-docs.mjs 从 workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# modules

共 1 项：可用 1。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [会话与消息](#moduleschat) | 可用 | 多轮对话的账本：一条会话（`Conversation`）由若干条消息组成，消息带角色、正文与完整消息体（能原样回灌给模型），按 `seq` 游标分页拉取历史，并与 Agent 串成「追加用户消息 → 跑一轮 → 落库答复」的完整对话。 |

---

<a id="moduleschat"></a>

### 会话与消息

- 标识：`modules.chat`
- 状态：**可用**

**是什么。** 多轮对话的账本：一条会话（`Conversation`）由若干条消息组成，消息带角色、正文与完整消息体（能原样回灌给模型），按 `seq` 游标分页拉取历史，并与 Agent 串成「追加用户消息 → 跑一轮 → 落库答复」的完整对话。

**解决什么。** 对话是所有 Agent 能力的承载面，而它最容易腐烂的不是性能，是语义：消息能不能改、翻页会不会重、越权返回 403 还是 404。这三件事一旦定错就要迁移数据。所以本模块把口径钉死——只追加（不提供 edit/delete）、`seq` 游标（不用 offset）、越权一律「不存在」。会话也**不**属于某个 agent 的私有状态，否则换个 agent 历史就丢了。

**不做什么。** 不做消息编辑与单条删除（消息是「当时模型看到了什么」的唯一证据，可改就等于回放与审计的结论可被事后重写；要「重说一遍」就追加一条新的）；不做 SSE 传输（`stream_chat` 只产出抽象事件，编码属于适配层）；不做跨会话检索（那是知识库的活）；不做摘要压缩（`agentkit.compress` 已有策略，不复制一份阈值）；不做附件二进制存储与已读回执。

#### SDK 用法

```python
import asyncio

from apexpilot.agentkit import Agent
from apexpilot.agentkit.model import BaseModelProvider, ModelChunk, Usage
from apexpilot.kernel import ChatScope, ConversationNotFoundError, InMemoryChatStore
from apexpilot.modules.chat import ChatService


class EchoProvider(BaseModelProvider):
    @property
    def model_id(self) -> str:
        return "demo/echo"

    async def _astream(self, messages, *, tools=(), **options):
        yield ModelChunk(delta_text=f"收到：{messages[-1].text}")
        yield ModelChunk(usage=Usage(input_tokens=3, output_tokens=5), finish_reason="stop")


scope = ChatScope(tenant_id="acme", owner_id="alice")
# 内存版够跑测试与 demo；要"重启不丢"就换 adapters 里的 SQLite 参考实现：
#   from apexpilot.adapters.sqlite import SqliteChatStore
#   chat = ChatService(SqliteChatStore("chat.db"))
chat = ChatService(InMemoryChatStore())
conversation = chat.create(scope, title="发布流程")


async def say(text: str) -> None:
    agent = Agent(name="echo", instructions="简短回答。", model=EchoProvider())
    async for event in chat.stream_chat(scope, conversation.id, text, agent=agent):
        if event.message is not None:
            print(event.kind, event.message.seq, event.message.role, event.message.text)
        elif event.agent_event is not None:
            print("  ", event.agent_event.type.value)


asyncio.run(say("把发布顺序讲一遍"))   # user_appended 1 user … assistant_appended 2 assistant

page = chat.page(scope, conversation.id)
print([m.seq for m in page.messages], page.next_after, page.has_more)   # [1, 2] 2 False

# 越权：别人既读不到，也问不出「这个 id 到底存不存在」
try:
    chat.get(ChatScope(tenant_id="acme", owner_id="bob"), conversation.id)
except ConversationNotFoundError as exc:
    print("越权：", exc)
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m examples.demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# ① 建会话
CID=$(curl -s -X POST localhost:8000/chat/conversations -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"title":"发布流程"}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')

# ② 说一句：用户那句先落库，答复在流跑完后落库
curl -s -X POST "localhost:8000/chat/conversations/$CID/turn" \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"text":"现在几点？"}'
# => {"events":[{"kind":"user_appended",…},{"kind":"agent_event",…},
#               {"kind":"assistant_appended",…}],
#     "page":{"messages":[{"seq":1,"role":"user"},{"seq":2,"role":"assistant"}],
#             "next_after":2,"has_more":false}}

# ③ 游标翻页：after_seq 传上一页的 next_after，不会重也不会漏
curl -s "localhost:8000/chat/conversations/$CID/messages?after_seq=0&limit=1" \
  -H "authorization: Bearer $TOKEN"
# => {"messages":[{"seq":1,…}],"next_after":1,"has_more":true}

# ④ 越权：换个 sub 拿同一个 id，一律 404（403 等于承认「存在但无权」）
BOB=$(curl -s -X POST localhost:8000/auth/dev-token -H 'content-type: application/json' \
  -d '{"sub":"bob","scopes":["chat"]}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
curl -s -o /dev/null -w '%{http_code}\n' \
  "localhost:8000/chat/conversations/$CID/messages" -H "authorization: Bearer $BOB"
# => 404
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `text` | `string` | 是 | 说给这个会话的一句话。会先落库，再交给 agent 生成答复<br>例：`"把发布顺序讲一遍"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `events` | `array<object>` | 否 | 一轮对话的轨迹。user_appended → 若干 agent_event → assistant_appended；agent 没给最终消息时以 aborted 收尾且**不落库** |
| `page.messages` | `array<object>` | 否 | 落库的消息（seq / role / text / payload）。payload 是完整消息体，能原样回灌给模型 |
| `next_after` | `integer` | 否 | 下一页游标，直接传给 after_seq。seq 连续，所以 has_more 不必多取一条判断 |
| `has_more` | `boolean` | 否 | 后面还有没有消息 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_404` | 会话不存在，或存在但不属于你（两种情况故意同码） | 用别人的 conversation_id 拉历史 |
| `HTTP_400` | 入参不合法（text 为空 / limit 越界 / after_seq 非整数） | 把 limit 改成 999 后点运行 |
| `HTTP_403` | 没有 chat scope | 换成不带 chat scope 的 token 后点运行 |
| `aborted` | agent 流结束但没给最终消息，只留下用户那条 | 需要直接调 SDK（模型适配器异常结束） |

相关：`agentkit.agent-run`、`agentkit.compress`、`workbench.chat-selfcheck`、`workbench.chat-selfcheck`
