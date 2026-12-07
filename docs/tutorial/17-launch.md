# 17 上线

## 本章目标

把前 16 章的验收点合成一份**可以逐项打勾**的清单，然后交付。

**本章结束你有**：一份上线检查表，和五个「上线才会发现」的问题的答案。

---

## 17.1 「能跑」和「能上线」差在哪

前 16 章每一章结束时你都有「现在你的项目能做什么」。但把它们串起来**不等于**能上线，
因为上线还要回答三类新问题：

| 问题 | 属于哪一章的知识 |
|---|---|
| 出事时我在哪看？ | 计量、事件流、日志 |
| 它会不会在半夜自己干坏事？ | 配额、审批、沙箱、幂等 |
| 我改一行怎么确认没搞坏别的？ | 回放 |

## 17.2 逐章验收

每一项都要**真的跑过一遍**，不是在脑子里过。

| 章 | 验收动作 | 通过标准 |
|---|---|---|
| 01 | 起一个 agent 跑通一句对话 | 有输出，不是异常 |
| 02 | 换个 provider 只改一个地方 | 业务代码不动 |
| 03 | 工具被模型正确调用一次 | 参数对、返回值回到模型 |
| 04 | 流式输出 | 首字延迟明显小于整体 |
| 05 | 换成 `App` + 图 | 同一份 agent 逻辑跑在图上 |
| 06 | 无 `Principal` 的请求被拒 | 401，不是 500 |
| 07 | 知识库检索 | 返回段落 + 分数（注意 0 分也返回） |
| 08 | 断点恢复 | 重启后能续跑；重复恢复被拒 |
| 09 | 编排扇出 | worker 调用次数 = 拆出的子任务数 |
| 10 | 审批 | 未批准的敏感动作不执行 |
| 11 | 定时任务 | 重启后 `restore()` 装回来 |
| 12 | 沙箱 | 超限真的被杀；能力表与实际一致 |
| 13 | 三个门 | 同一 `Principal` 口径一致 |
| 14 | 配额 | 超限被拒，报错含主体/档位/数字 |
| 15 | 插件 | 装坏回滚，残留为 0 |
| 16 | 回放 | CI 无 key 也能跑 |

## 17.3 上线前必须实测的三件事

有三件事**在你本机测不算数**：

**一、沙箱能力在目标环境跑一遍。**

```python
for name, sb in registry.items():
    cap = sb.capabilities()
    print(name, cap.isolation.value, cap.summary())
    for note in cap.notes:
        print("   ", note)
```

原因具体：macOS 上 `memory_bytes` **不生效**（`RLIMIT_AS` 设不上），同一份代码在 Linux
上是 `True`。你本机验完就上线，等于没验。

**二、故意打一次超限。**

配额、超时、输出截断这三样，只有真触发过才知道它们工作。上线前用测试账号跑：

- 把配额调到 100 token，调几次直到被拒；
- 挂一个 `sleep(7200)` 的工具，确认它被杀；
- 让工具返回 10MB 字符串，确认被截断。

**三、录一份回放基线。**

```bash
APEXPILOT_TAPE_MODE=record pytest tests/          # 录一次
APEXPILOT_TAPE_MODE=replay pytest tests/          # CI 里放
```

基线要**提交进仓库**。没有基线，第一次改 prompt 时你没有对照物。

## 17.4 把内存换成 SQLite

第 08 章用的 `InMemoryChatStore` **重启就清空**。上线第一件事是换存储——接口是同一个
`ChatStore`，`ChatService` 一行都不用改：

```python
from apexpilot.adapters.sqlite import SqliteChatStore
from apexpilot.modules.chat import ChatService

store = SqliteChatStore("/var/lib/app/chat.db")   # 目录必须可写
chat = ChatService(store)
```

三条设计取舍，知道了才不会踩：

**1. 只 INSERT 不 UPDATE。** 历史是证据。`SqliteChatStore` 根本没有 `update` 方法
（`hasattr(SqliteChatStore, "update")` 为 `False`），要「改一条历史」只能追加新消息。

**2. seq 由存储分配，重启后接着涨。** 写 3 条得到 1/2/3；进程重启再写一条是 4，
不重排也不覆盖。翻页仍然用 `after_seq` 游标（08 章讲过为什么不能用 offset）。

实测：

```text
写入 3 条，seq: [1, 2, 3]
重开后读回: ['你好', '在', '继续']
全部 seq: [1, 2, 3, 4]
跨用户查: ConversationNotFoundError | CONVERSATION_NOT_FOUND: 会话 conv-... 不存在
```

**3. scope 进 WHERE 条件。** 拿别人的 `owner_id` 去查同一个会话 id，返回的是「不存在」
而不是「无权访问」——**不泄露「这个 id 存在」这个事实**。

### A2A 任务也要换

`MemoryTaskStore` 同样撑不过重启，而 A2A 客户端可能隔很久才来 `tasks/get`：

```python
from apexpilot.adapters.sqlite import SqliteTaskStore
from apexpilot.gateway.a2a.models import Task, TaskStatus, TaskState

tasks = SqliteTaskStore("/var/lib/app/a2a.db")
tasks.put(Task(id="task-1", context_id="ctx-1",
               status=TaskStatus(state=TaskState.SUBMITTED)))
```

与聊天存储的关键差别：**同一个 `task_id` 是 REPLACE**。状态推进（submitted → working）
会反复写同一个 id，所以推进不产生重复行：

```text
写入后: submitted
推进后: working | 条数: 1
重启后: working | 按 context 查: 1
查不到: None
```

注意最后一个：`SqliteTaskStore.get()` 查不到返回 `None`，而 `ChatStore.get()` 也返回
`None`——两者都不抛异常，「能不能用」的判断在 `ChatService.get()` 那一层。

### 两个都要 `close()`

SQLite 连接跨线程共享（`check_same_thread=False`），写入靠锁串行化。**别在一个进程里开多个
store 指向同一个文件**，也别把 `close()` 忘了。

**多副本部署时 SQLite 只是单机方案**：两个副本写同一个文件会锁冲突。要么按用户分片，
要么自己实现一个 PostgreSQL 版 `ChatStore`——协议只有 `create/get/list/append/page` 五个方法，
照着 `SqliteChatStore` 抄一遍即可。

## 17.5 上线检查表

### 安全

- [ ] 每个入口都有鉴权，匿名请求被拒（不是 500，是 401）
- [ ] `Principal` 的 `tenant_id` 与 `subject_id` 都从可信来源取，不信任请求体
- [ ] 沙箱在目标环境实测过，每条 `False` 都有书面理由
- [ ] 高危工具（重启、删数据、改配置）都在审批后面
- [ ] MCP 暴露面显式列出，插件 `mcp` 字段默认 `None`
- [ ] 凭证走环境变量/密钥管理，不进命令行、不进日志

### 成本

- [ ] 配额按租户配了，不是全局一套
- [ ] 记账 `recorder` 落库，不是只存内存
- [ ] 配额账本不是内存实现（重启清零、多副本不共享）
- [ ] 知道配额是限速闸，限额设成真实预算的 80%~90%

### 可观测

- [ ] 能看到「某租户某模型今天用了多少」
- [ ] 失败调用在 meter 上有 `ok=False` 的记录
- [ ] 插件加载结果写日志（含 `stage` 和 `remedy`）
- [ ] 定时任务的 `restore()` 报告在启动日志里

### 故障恢复

- [ ] **会话与 A2A 任务存储不是内存实现**（换 `SqliteChatStore` / `SqliteTaskStore`，见 17.4）
- [ ] 审批 + 检查点：进程重启后能从断点继续
- [ ] 定时任务：重启后 `restore()` 装回来
- [ ] 幂等键用计划时刻，同一 slot 不会跑两次
- [ ] 事件先落库再推送

## 17.6 五个「上线才发现」的问题

这些都是前面埋的伏笔，上线时集中爆发：

**1. 配额是内存账本。** 重启即清零，多副本各算一份。表现：额度看起来永远用不完。
→ 换数据库实现。

**2. 定时任务在多副本上重复跑。** 单机多进程时调度器是「每进程各一份」。
→ 幂等键 + 抢锁，或者只让一个副本跑调度。

**3. A2A 那条路上配额另算。** 身份口径不一致，HTTP 和 A2A 用了两套主体 id。
→ 统一用 `Principal`，第 13 章第 7 节。

**4. 知识库检索返回一堆 0 分段落。** `search` 取 `top_k` 就返回，不按分数过滤。
→ 自己设 `min_score`。

**5. 定时任务静默消失。** 忘了 `restore()`，或者 `restore()` 的 `skipped` 没看。
→ 启动时检查 `report.ok`，不 ok 就报警。

## 17.7 你可能还想要的

写到这里，前 16 章覆盖了「多租户智能体平台」的主干。还有几条常见需求，框架提供了能力
但本书没展开：

| 需求 | 去哪看 |
|---|---|
| **完整可跑的项目** | `sdk/examples/ops_assistant/`（编排 + 审批 + 断点装在一起，`python -m ops_assistant` 直接跑，不需要 key） |
| 沙箱换成 Docker / microVM | `agentkit/sandbox/docker.py`、`microvm.py` |
| 账本换数据库 | 实现 `QuotaLedger` 协议 |
| 定时任务分布式只跑一次 | 自己加抢锁，调度器不管这个 |
| 前端工作台 | `workbench/`（能力清单由 manifest 自动生成） |
| 更多模型协议 | `providers/`（已有 OpenAI 兼容、Anthropic） |

## 17.8 这本书的读法

三遍：

**第一遍** 顺着 01→16 做，每章跑通「现在你的项目能做什么」。
**第二遍** 带着自己的业务需求重做 09、10、13 三章——编排、审批、门面是最需要按业务定制的。
**第三遍** 只看每章的第一节和最后一节：「为什么需要这个」和「现在你有什么」。

框架能给的到第 16 章为止。剩下的是你的业务。

---

**全书完。**

回到 [目录](README.md)｜出问题时先看 [quickstart](../quickstart.md) 和 [能力清单](../能力清单.md)

> 🧪 **可以点着看**：`cd workbench && npm run dev` → 「使用方案」→ **⑪ 叠加层：鉴权 / 限流 / 计量 / 策略**（上线前要验的那几层，都能点一遍）
