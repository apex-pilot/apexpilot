# 11 定时与推送

## 本章目标

把巡检从「人点一下」变成「到点自己跑」，并且进程重启后任务还在。

**本章结束你有**：每 5 分钟自动巡检、每天凌晨清理；错过的时间点知道该怎么处理；
重启后任务自动装回来；同一件事不会被跑两遍。

---

## 11.1 两种触发方式，别混着用

| 方式 | 谁决定 | 适合 |
|---|---|---|
| 请求驱动 | 人 | 交互式问答（前 10 章） |
| **时间驱动** | 时钟 | 巡检、清理、日报（本章） |

把巡检写成 `while True: sleep(300)` 有三个具体问题：进程重启就断、多副本会重复跑、
错过了没法补。本章用框架的调度器代替。

## 11.2 三档表达式

```python
from apexpilot.kernel.scheduler import At, Cron, Interval

Interval(300)                 # 每 300 秒
Interval(300, jitter=10)      # 每 300 秒 ± 10 秒抖动
At(datetime(2026, 12, 7, 3, 0, tzinfo=timezone.utc))    # 一次性，到点跑完就没
Cron("0 3 * * *")             # 每天 03:00
```

`Interval` 的 `jitter` 在多副本部署时有用：不加抖动，N 个副本会在同一秒一起打下游。

`Cron` 是标准五字段（分 时 日 月 周），一个语义容易踩：

```python
Cron("0 0 1 * 1")     # 每月 1 号 或 每周一 → 取「或」，不是「且」
```

POSIX 就是这样定的。改成「且」看着更符合直觉，但会让照着标准写表达式的人得到完全不同的
行为——**这类「比标准更聪明」的改动最难排查**。

表达式写错不该等到第一次触发才暴露：

```python
Cron("0 3 * *")
# CronError: cron 表达式必须是 5 个字段（分 时 日 月 周），当前 4 个：'0 3 * *'

Cron("60 * * * *")
# CronError: 分钟字段超出范围 0-59：'60'
```

## 11.3 停机期间错过的时刻：补还是不补

进程不会一直活着。发布、扩缩容、机器重启——停机 10 分钟，期间该触发的 10 次怎么办？

```python
from apexpilot.kernel.scheduler import MisfirePolicy

MisfirePolicy.SKIP   # 默认：只跑当前这次，历史丢掉
MisfirePolicy.ALL    # 把错过的逐个补完
```

**默认是 `SKIP`**，因为补跑在多数场景下是灾难：停机一小时 × 每分钟 = 60 次任务瞬间涌入，
把下游打挂。但有些任务必须补（比如「每小时结算一次」，漏一小时就少一条账）。

实测差距（每分钟一次，停机 10 分钟）：

```
停 10 分钟后 SKIP 补跑次数: 1 | ALL 补跑次数: 10
```

选 `ALL` 之前先问自己：如果一次涌入 60 个，下游扛得住吗？扛不住就先补队列，不是补执行。

框架里只有这两档，没有中间档。曾经设计过第三档「补一次但保持相位」，实现后发现它在严格
推进的表达式上算出的下次时刻与 `SKIP` 完全相同——**两个名字一样的行为比少一档更伤人**。

## 11.4 任务重起来要能装回去

调度器实例在内存里，重启就没了。所以任务定义要持久化：

```python
from apexpilot.modules.schedule import JobSpec, MemoryScheduleStore, ScheduleService

service = ScheduleService(app.ctx.scheduler, MemoryScheduleStore())

# ① 先注册处理器：名字 → 函数
service.register_handler("inspect_services", run_inspection)

# ② 再注册任务：处理器按名字引用，不存函数对象
service.add(
    JobSpec(
        job_id="inspect-every-5min",
        schedule="interval:300",
        handler_ref="inspect_services",
        misfire="skip",
        enabled=True,
    )
)

# ③ 启动时把库里的任务装回来（这一步不能忘）
report = service.restore()
```

三个设计点：

**处理器用名字引用，不存函数对象。** 函数对象不能序列化，存库之后重启必然失效。名字还有个
好处：改实现不用改数据。

**`JobSpec` 在构造期就把表达式解析一遍。** 写错的 cron 在 `add` 时就报错，而不是等到凌晨
三点该跑的时候才发现——那时候没人看着。

**`restore()` 是必须显式调的一步。** 它返回 `RestoreReport`，两个字段：

- `restored`：装回来的 `job_id` 元组；
- `skipped`：每个跳过都是一条 `(job_id, 原因)`——不是数字，是带原因的二元组。

跳过通常是「处理器不存在」：数据库里有任务，但这次启动没注册对应 handler。这种情况必须
能看到，否则表现是「任务静默消失」：

```
未注册 handler 就 restore: restored=() skipped=(('inspect-5m', "处理器 'inspect' 未注册"),) ok=False
```

`report.ok` 就是 `not skipped`，可以直接用来在启动日志里报警。

## 11.5 幂等：为什么这一节不能省

定时任务最常见的事故不是「没跑」，是**「跑了两次」**。

触发路径上有三个地方会产生重复：

| 来源 | 怎么重复 |
|---|---|
| 多副本部署 | 两个进程各自 `tick`，同一时刻各跑一次 |
| 重试 | 第一次超时但实际成功，重试再跑一次 |
| 人工补跑 | 值班同学看到没告警，手动点一次 |

后果具体是什么：两次巡检 = 两封告警邮件 = 值班群里以为出了两个不同的问题。

解法在**副作用**那一层加幂等键，不是靠调度器保证。框架提供了 `idempotent` 装饰器：

```python
from apexpilot.agentkit.idempotency import idempotent

@idempotent(key=lambda slot, **_: f"inspect:{slot}", ttl=3600)
async def run_inspection(slot: str) -> dict:
    """同一个 slot 在 1 小时内只真正执行一次。"""
    ...
```

三个要点：

**`slot` 用计划触发时刻，不是 `now()`。** 用 `now()` 的话，晚 3 秒重试就换了键，等于没有
幂等——这是幂等实现里最常见的写法错误。

**`key` 在装饰方法时几乎总该显式传。** 省略 `key` 时默认用「函数名 + 参数指纹」，
而装饰在方法上时指纹里包含 `self`，实例的 `repr` 带内存地址，同一个对象两次调用也会算出
不同 key。类里的方法一定要写 `key=lambda self, ...`。

**要跨多个函数去重就传同一个 `store`。** 默认每个被装饰的函数各建一个内存去重表；
「同一业务键在两条路径上都要去重」时必须共享：

```python
from apexpilot.agentkit.idempotency import MemoryIdempotencyStore

shared = MemoryIdempotencyStore()
@idempotent(key=..., store=shared)
async def run_inspection(slot): ...
```

另外它做了**双检**：拿到锁之后再查一次缓存。没有这一步，两个并发调用会排在锁上，前一个
算完了后一个照样再算一遍。

多副本场景还有一层：让只有一个副本能触发。单机多进程时调度器的任务是「每进程各一份」，
真正要多副本只跑一次，得靠抢锁（数据库行锁 / Redis SETNX），这部分框架不做。

## 11.6 验证

```
cron '0 3 * * *' 从 01:30 起下次: 2026-12-07T03:00:00+00:00
cron '*/15 * * * *' 下次        : 2026-12-07T01:45:00+00:00
cron '0 0 1 * 1' 日周同时受限    : 2026-12-14T00:00:00+00:00 （日与周取或）
非法 '0 3 * *' -> CronError | cron 表达式必须是 5 个字段（分 时 日 月 周），当前 4 个：'0 3 * *'
非法 '60 * * * *' -> CronError | 分钟字段超出范围 0-59：'60'
停 10 分钟后 SKIP 补跑次数: 1 | ALL 补跑次数: 10
```

重启恢复 + 幂等（同一段脚本）：

```
① 首次启动 任务数: 1
② 重启后未 restore 任务数: 0                                    ← 不 restore 就是 0 个任务
   未注册 handler 就 restore: restored=() skipped=(('inspect-5m', "处理器 'inspect' 未注册"),)
③ 注册后 restore: restored=('inspect-5m',) skipped=() | 任务数=1
   下次触发时间已有值: True
④ 幂等 真实执行次数: 2 | 返回: done-...T03:00 done-...T03:00 done-...T03:05
```

第 ④ 行是本章最该记住的一条：**三次调用只真实执行了两次**。同一个 slot
（`2026-12-07T03:00`）第二次直接返回缓存结果，值完全一致；换了 slot 才真的再跑一次。
这就是重试和多副本下不会发两封告警的原因。

调度器支持注入时钟（`Scheduler(clock=...)`）和手动 `tick(moment)`——所以上面这些验证
不需要真等到凌晨三点，测试里也不该真等。

## 11.7 推送：把结果送出去

任务跑完，结果要给到人。框架提供事件流（`gateway/event`）和 SSE，典型形态：

```python
@app.post("/inspect/{job_id}/trigger")
async def trigger(job_id: str):
    result = await run_inspection()
    await events.publish(f"inspect.{job_id}", result)   # 推给订阅方
    return {"ok": True}
```

顺序上有个坑：**先写库再推事件**。反过来（先推后写）在网络重试时会造成「收到了告警但库里
查不到这次执行」，值班同学会以为是幻觉。

## 11.8 现在你的项目能做什么

- 定时任务三类表达式，写错在注册时就报；
- 错过的时刻按 `SKIP` / `ALL` 两档处理，默认不补；
- 任务持久化，重启自动装回，丢了的能在 `RestoreReport` 里看到；
- 幂等键用计划时刻而不是当前时刻；
- 结果先落地再推送。

> 🧪 **可以点着看**：`cd workbench && npm run dev` → 「使用方案」→ **⑧ 后台任务：查、看、取消**

## 下一章

现在 agent 能加工具了，但**工具是代码，代码跑在你这台机器上**。客户给一个「执行 shell 命令」
的工具，或者你自己接了一个外部 MCP server 提供的工具——它删你的库、读你的凭证、挖矿，
你拿什么挡住它？下一章加沙箱。
👉 [12 沙箱](12-sandbox.md)
