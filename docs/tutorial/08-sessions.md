# 08 会话与断点

## 本章目标

三件不同的「记住」，本章补齐：

| 要记住的 | 用什么 | 活多久 |
|---|---|---|
| 这次对话说了什么 | `ChatService` | 永久（删才没） |
| 借出去的连接/进程 | `SessionPool` | 一次请求 |
| 任务执行到哪了 | `Checkpoint` | 到任务结束（或被清理） |

名字都叫「会话」，但混用会出真问题——最后一段讲了三种典型后果。

**本章结束你有**：多轮对话能存能翻页，长任务在进程重启后能从断点续跑。

---

## 8.1 对话历史：只追加 + seq 游标

```python
from apexpilot.agentkit.message import Message
from apexpilot.kernel.chat import ChatScope, InMemoryChatStore
from apexpilot.modules.chat import ChatService

chat = ChatService(InMemoryChatStore())

scope = ChatScope(tenant_id="acme", owner_id="alice")
conv = chat.create(scope, title="磁盘满排查")

chat.append(scope, conv.id, Message.user("api 那台机器磁盘满了"))
chat.append(scope, conv.id, Message.assistant("先确认是日志还是数据盘"))
chat.append(scope, conv.id, Message.user("是日志盘"))

page = chat.page(scope, conv.id, limit=10)
print([(m.seq, m.role, m.text) for m in page.messages])
# [(1, 'user', 'api 那台机器磁盘满了'), (2, 'assistant', '先确认是日志还是数据盘'), (3, 'user', '是日志盘')]
print(page.has_more, page.next_after)
# False 3
```

**`ChatScope` 要两段（租户 + 所有者），不是一段**：

| 只给 | 后果 |
|---|---|
| 只有 `tenant_id` | 同租户内谁都能读别人的对话 |
| 只有 `owner_id` | 跨租户 id 撞了就串（用户名/工号在多个租户重名是常态） |

翻页用 `seq` 游标，不用 offset：

```python
page = chat.page(scope, conv.id, after_seq=2, limit=10)
print([(m.seq, m.text) for m in page.messages])
# [(3, '是日志盘')]
```

offset 分页在「边聊边翻」时必然重复或漏条（新消息插到前面就错位）。`seq` 由 store 单调分配，
`has_more` 因此不需要多取一条来判断——「当前最大 seq 是否大于本页最后一条」就是准确答案。

只追加的代价是**没有编辑和删除**。需要「重说一遍」时追加一条新消息，而不是改上面那条
——改历史会让审计对不上，而且模型看到的上下文和日志里的不再是同一份。

三条不做：不做消息编辑、不做 SSE 编码（第 11 章）、不做跨会话检索（第 7 章的知识库干这个）。

## 8.2 会话池：别把连接打爆

一个「会话」也可以指**一条有状态的资源**：数据库连接、SSH 连接、浏览器上下文。它们的共同点
是开一个很贵、且有天然上限。

```python
from apexpilot.adapters.session import PooledSessionProvider, SessionPoolError

pool = PooledSessionProvider(
    factory=lambda: connect_to_some_backend(),
    max_size=2,
    acquire_timeout=0.2,
)

try:
    with pool.session() as handle:       # 借；退出 with 自动还
        handle.do_something()
except SessionPoolError:
    ...                                  # 等不到名额
```

真实并发压测（4 个线程抢 2 条，每条占用 300ms）：

```
['ok', 'ok', 'timeout', 'timeout']
```

两个必须记住的点：

- **它是同步阻塞的**（`Condition.wait`）。放进 async 协程会卡住事件循环，卡多久就多久。
  正确写法是把整个「借-用-还」包进同步函数再 `asyncio.to_thread`；
- **多 worker 部署时 `max_size` 每个进程各算一份**，总连接数 = `max_size × worker 数`。
  这是部署时最常见的一笔误账（第 17 章会再提一次）。

完整规则（空闲回收、坏会话不放回池、`closer`）见
[quickstart 第 13 节](../quickstart.md#13-会话)。

## 8.3 检查点：执行到哪了

故障排查不是一句话的事：查日志 → 查指标 → 查变更 → 给结论，中间可能被人打断、进程可能重启。
检查点存的是**执行快照**：

```python
from apexpilot.agentkit.checkpoint import Checkpoint, MemoryCheckpointStore

checkpoints = MemoryCheckpointStore()

checkpoints.save(
    Checkpoint(
        thread_id="conv-1",
        version=1,
        stack=({"graph_id": "triage", "node_id": "investigate"},),
        state={"step": 1, "findings": ["disk 92%"]},
    )
)
```

五个字段各有职责：

| 字段 | 是什么 | 为什么需要 |
|---|---|---|
| `thread_id` | 这次执行的身份 | 一个会话可能跑多次任务 |
| `version` | 同线程内单调递增、**不可重复** | 旧版本被覆盖就失去了「恢复到哪一步」的意义 |
| `stack` | 执行栈（外层 → 内层） | 嵌套图恢复时要知道回到哪一层、哪个节点 |
| `state` | 那一刻的状态 | 真正的业务数据 |
| `event_offset` | 最后一条已发事件的序号 | 第 11 章续推事件时从这之后补；`-1` 表示没接事件流 |

`version` 重复时 `save` 直接报错，**不静默覆盖**：`CheckpointError: 线程 't' 的检查点 v1 已存在（版本号必须唯一，不能覆盖历史）`。这一点很关键：静默覆盖会让「恢复到 v1」这句话变得不可信，而且覆盖掉的往往正是审批指向的那个版本。

另一个构造期就拦下的约束：**`stack` 不能为空**（`ValueError: stack 不能为空——空栈意味着没有可恢复的位置`）。第一次写很容易随手给个 `stack=()`，它不会跑通。

## 8.4 恢复：四道校验

检查点本身不驱动执行，它只是快照。真正的恢复要把「快照 + 触发它的那条审批」一起交给
`plan_resume`：

```python
from apexpilot.agentkit.checkpoint import (
    InterruptStatus, MemoryInterruptStore, PendingInterrupt, plan_resume,
)

interrupts = MemoryInterruptStore()
interrupts.create(
    PendingInterrupt(
        approval_id="ap-1",
        thread_id="conv-1",
        checkpoint_version=1,        # fencing token：必须和检查点版本一致
        node_id="restart_service",
        request="重启 api 服务",
    )
)
interrupts.resolve("ap-1", InterruptStatus.APPROVED, by="oncall-alice", reason="确认是内存泄漏")

plan = plan_resume(checkpoints, interrupts, "ap-1")
print(plan.thread_id, plan.checkpoint.state, plan.interrupt.status.value)
# conv-1 {'step': 1, 'findings': ['disk 92%']} approved
```

`plan_resume` 做四道校验，每道都对应一种真实事故。下面是实际跑出来的拒绝理由：

| 情形 | 异常与真实文案 |
|---|---|
| 还没批就想跑 | `CannotResumeError: 审批 'ap-3' 处于 pending 状态，不能用于恢复（只有 approved 能继续）` |
| 同一个批跑第二遍 | `AlreadyResumedError: 审批 'ap-1' 已在 2026-12-06T13:24:48+00:00 被消费，不能重复恢复执行` |
| 状态已被推进 | `StaleInterruptError: 审批 'ap-2' 指向线程 'conv-1' 的检查点 v1，但当前最新为 v2——状态已被推进，拒绝用旧审批恢复` |

第三道就是 **fencing**：审批带着版本号进门，恢复时必须和最新版本一致。没有它，一个
「三天前的批准」能把已经推进到很后面的状态拽回去重跑。

第四道是**只能恢复一次**：`mark_resumed` 用条件更新原子认领，两个执行者同时拿同一个批准
恢复时只有一个成功。注意它和 `resolved_at` 是两件事——`resolved_at` 是「人做了决定」，
`resumed_at` 是「这个决定被执行了」。批准不等于执行；同一个批准只能执行一次，否则副作用
会重复发生两次（第 10 章展开审批本身）。

> 恢复**执行**需要把 `plan` 喂回图执行器（第 9 章），检查点只保证「材料齐全且可信」。

## 8.5 三种「会话」混用会怎样

| 错误用法 | 症状 |
|---|---|
| 用 `ChatService` 存「任务执行到哪」 | 消息是追加的，恢复时无法区分「第 3 条消息之后」和「第 3 个节点之后」 |
| 用 `Checkpoint` 存对话历史 | 每轮覆盖一次，上一轮说了什么全丢 |
| 用 `SessionPool` 当对话存储 | 连接还回去就没了，跨请求什么都读不到 |

判断标准很简单：**要顺序和完整 → 历史；要状态快照 → 检查点；要省资源 → 池。**

## 8.6 验证

```bash
python - <<'PY'
from apexpilot.agentkit.checkpoint import Checkpoint, MemoryCheckpointStore
cp = MemoryCheckpointStore()
STACK = ({"graph_id": "t", "node_id": "n"},)      # 空栈会被拒
cp.save(Checkpoint(thread_id="t", version=1, stack=STACK, state={"step": 1}))
print(cp.latest("t").state)                          # {'step': 1}
try:
    cp.save(Checkpoint(thread_id="t", version=1, stack=STACK, state={"step": 2}))
except Exception as exc:
    print(type(exc).__name__, exc)                   # CheckpointError: 版本号必须唯一
PY
```

## 8.7 现在你的项目能做什么

- 对话按租户+所有者隔离存放，可游标翻页；
- 长任务有快照，重启后能拿到「恢复了要做什么」的完整材料；
- 审批只能消费一次，旧审批不能拉动已推进的状态；
- 三种「会话」各归其位，不会互相污染。

> 🧪 **可以点着看**：`cd workbench && npm run dev` → 「使用方案」→ **⑥ 长对话：压缩 + 记忆召回**

## 下一章

现在是一个 agent 从头查到尾。真实故障要分头查：日志一个人、指标一个人、变更记录一个人，
最后汇总。下一章用多智能体编排把它们拆开再合起来。
👉 [09 多智能体编排](09-orchestration.md)
