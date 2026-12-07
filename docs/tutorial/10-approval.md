# 10 人工审批

## 本章目标

让高危动作**停下来等人**，并且人可能几小时后才批——那时进程早重启了。

**本章结束你有**：重启服务、改配置这类动作必须有人批准；批准后能从断点继续执行；
同一个批准不会执行两次。

---

## 10.1 审批不是事后审计

两种做法看起来都叫「有审批」，差别在**副作用发没发生**：

| 做法 | 表现 |
|---|---|
| 事后审计 | 动作已执行，事后记录「某人批准过」。出事时不可回收 |
| **停下来等** | 动作没执行，等到批准才执行。出事时只是「没做」 |

不可回收的事只能选第二种。本章实现的是第二种：图执行到敏感节点**挂起**，落下一条待审批
记录，等人批了再 `resume`。

## 10.2 三种模式：几个人点头才算通过

```python
from apexpilot.agentkit.approval import ApprovalMode, ApprovalPolicy

ApprovalPolicy(assignees=("alice", "bob"))                               # ANY（默认）
ApprovalPolicy(assignees=("alice", "bob"), mode=ApprovalMode.ALL)        # 会签
ApprovalPolicy(assignees=("a", "b", "c"), mode=ApprovalMode.QUORUM, required=2)   # 两票
```

| 模式 | 通过条件 | 用在 |
|---|---|---|
| `ANY` | 任一可审批人批准 | 高危但可逆、要求「有人看过」 |
| `ALL` | 全部可审批人都批准（会签） | 涉及多个团队，谁都不能被绕过 |
| `QUORUM` | 批准票数达到 `required` | 值班组多人，任意两票即可 |

一条设计细节：**`ALL` 模式下 `assignees` 不允许为空**。

```python
ApprovalPolicy(mode=ApprovalMode.ALL)     # ValueError
```

原因是「空集合的全部成员都同意」在数学上**恒真**——允许它等于让 `ALL` 变成自动放行，而且
没有任何报错。这类「看起来更严格、实际更宽松」的默认值是安全配置里最危险的一种。

反过来 `ANY` + 空 `assignees` 是合法的，含义明确：**任何调用方都能批**。适合「先挂个审批
留痕迹，以后再收紧名单」的阶段，但别在生产高危动作上这么配。

## 10.3 一条审批的一生

```python
from apexpilot.agentkit.approval import (
    ApprovalService, Decision, InterruptStatus, MemoryApprovalStore,
)
from apexpilot.agentkit.checkpoint import MemoryInterruptStore, PendingInterrupt

interrupts = MemoryInterruptStore()

# ① 图执行到敏感节点：落下待审批记录（这一步在执行器里自动发生）
interrupts.create(
    PendingInterrupt(
        approval_id="ap-1",
        thread_id="conv-1",
        checkpoint_version=1,          # 快照版本，恢复时用它做 fencing
        node_id="restart_service",
        request="重启 api 服务",
    )
)

# ② 挂策略：谁批、几人批、超时怎么办
service = ApprovalService(interrupts, MemoryApprovalStore())
service.open(
    "ap-1",
    ApprovalPolicy(assignees=("alice", "bob"), timeout_seconds=3600),
)

# ③ 人投票
record = service.decide("ap-1", "alice", Decision.APPROVE, reason="确认是内存泄漏")
print(record.status)      # InterruptStatus.APPROVED
print(record.resolved_by) # alice
```

注意 ① 和 ② 是两步：`create` 是「有件事要批」，`open` 是「按什么规矩批」。分开的好处是
策略可以后来改（`open` 重复调用会覆盖策略，因为策略是配置），而审批记录本身不动。

`decide` 返回的 `status` 有四种结局：

| 状态 | 含义 |
|---|---|
| `PENDING` | 还没到通过条件（`ALL` 缺票、`QUORUM` 票数不够） |
| `APPROVED` | 达到通过条件 |
| `REJECTED` | 有人否决，或策略判定驳回 |
| `EXPIRED` | 超时且策略是 `EXPIRE`（默认） |

## 10.4 超时与驳回：不替人做决定

```python
ApprovalPolicy(
    assignees=("alice",),
    timeout_seconds=3600,
    on_timeout=TimeoutAction.EXPIRE,    # 默认：只标过期，不替人决定
    on_reject=RejectAction.ABORT,       # 默认：驳回即中止
)
```

**`on_timeout` 默认是 `EXPIRE`，不是 `APPROVE`**。超时自动批准是最容易埋雷的默认值——
半夜没人看手机时，所有高危动作都会被自动放行。要自动批准必须显式写
`on_timeout=TimeoutAction.APPROVE`，让这个决定在代码里可见。

`on_reject` 两种：

| 值 | 驳回后 |
|---|---|
| `ABORT`（默认） | 这次执行终止 |
| `RETRY` | 重跑该节点（比如「换个方案再提一次」） |

用 `service.should_retry(approval_id)` 判断，不用自己翻策略：

```python
if service.should_retry("ap-1"):
    ...   # 重跑节点，重新走审批
```

## 10.5 和检查点接上：批准之后怎么继续

批准只是「允许执行」，还没执行。真正继续要交给 `App.resume`——它内部会走第 8 章那四道校验：

```python
from apexpilot.agentkit.approval import Decision

# 人批准
service.decide("ap-1", "alice", Decision.APPROVE, reason="确认是内存泄漏")

# 恢复执行（内部：plan_resume 校验 → mark_resumed 认领 → 从检查点继续跑）
result = app.resume("ap-1")
```

`app.resume` 覆盖了第 8 章的四道校验，任何一道不过都会抛：

| 异常 | 触发 |
|---|---|
| `CannotResumeError` | 审批还是 `pending` |
| `AlreadyResumedError` | 这个批准已经执行过了 |
| `StaleInterruptError` | 检查点版本已推进，这条批准作废 |
| `MissingCheckpointError` | 检查点被清理策略删掉了 |

**为什么「批准」和「执行」必须分开成两个状态**：`resolved_at`（人做了决定）和
`resumed_at`（决定被执行了）是两件事。中间可能隔着进程重启、部署、甚至几个小时的排队。
把它们合成一个字段，就会出现「批准了但没执行」和「批准了执行了两次」两种状态都无法表达。

## 10.6 验证

三种模式 + 越权 + 驳回的真实输出：

```
ANY  一人批准 : approved by alice
ALL  第一票   : pending
ALL  第二票   : approved
QUORUM 1 票   : pending
QUORUM 2 票   : approved
越权批准      : UnauthorizedApproverError | 审批人 'mallory' 不在可审批名单中（允许：['alice']）
驳回          : rejected should_retry = True
```

两条值得注意：

- **`ALL` / `QUORUM` 的第一票返回 `pending` 而不是报错**。这是正常的中间态，不是失败——
  返回值是「当前状态」而不是「这次投票的结果」；
- **越权批准被明确拒绝并列出允许名单**：`不在可审批名单中（允许：['alice']）`。
  错误信息里带允许名单，排障时不用去查配置。

## 10.7 现在你的项目能做什么

- 高危动作必须停下来等人，不是事后补记录；
- 三种通过条件可选，`ALL` 空名单这种「恒真放行」被构造期拦住；
- 超时默认只标过期，不替人做决定；
- 批准与执行分成两个状态，同一个批准只能执行一次；
- 恢复走检查点，进程重启不丢进度。

> 🧪 **可以点着看**：`cd workbench && npm run dev` → 「使用方案」→ **② 工具调用与审批中断**

## 下一章

现在巡检要靠人点「查一下」。客户要的是**每 5 分钟自动巡检，异常主动推给我**。
下一章加定时任务和事件流，把「人拉」变成「系统推」。
👉 [11 定时与推送](11-schedule.md)
