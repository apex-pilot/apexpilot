# 14 计量与账单

## 本章目标

让每个 token 都有归属，并且**在花超之前拦住**。

**本章结束你有**：按主体计的用量、超限直接拒、失败调用也留痕、账单能对上。

---

## 14.1 计量和配额是两件事

| | 回答什么 | 出错的后果 |
|---|---|---|
| 计量（Meter） | 谁用了多少 | 账单对不上，查不出是谁花的 |
| 配额（Quota） | 还能不能用 | 半夜跑爆额度，第二天才知道 |

两者都要有。只有计量，是事后看账单；只有配额，是拦住了但不知道谁用的。

## 14.2 路由名和供应商解耦

```python
from apexpilot.gateway.model import ModelRoute

ModelRoute(name="smart", provider=openai_provider)
ModelRoute(name="cheap", provider=deepseek_provider)
```

`name` 是对外名字（`smart`），`provider.model_id` 是供应商真名（`openai:gpt-4o`）。**故意分开**：
调用方不该知道背后是谁。今天 `smart` 是某个大模型，明天换成本地模型，调用方代码一行不动。

同时路由还能挂权限：

```python
ModelRoute(name="smart", provider=p, requires_scope="model:smart")
```

没有 `model:smart` 这个 scope 的主体调不了这条路由——第 06 章的 `Principal.scopes` 在这里
真正起作用。

## 14.3 准入顺序

`ModelGateway` 每次调用按固定顺序走：

```
路由 → scope → 配额 → 执行 → 结算
```

```python
from apexpilot.gateway.model import ModelGateway

gw = ModelGateway(routes=[ModelRoute(name="smart", provider=p)])
response = await gw.ainvoke(principal, "smart", [Message.user("查一下")])
```

顺序有意义：**先认路由再查配额**。反过来（先查配额再认路由）会让「未知路由」消耗配额，
调用方写错一个模型名就把额度扣了。

未知路由的报错带可用列表：

```
model_not_found: 未知模型路由 'nope'；可用：smart
```

## 14.4 配额：累计、窗口、多档并存

```python
from apexpilot.gateway.model import QuotaGrant, QuotaLimit, StaticQuotaPolicy

policy = StaticQuotaPolicy(QuotaGrant(limits=(
    QuotaLimit(name="daily", tokens=1_000_000, window_seconds=86400),   # 日窗口
    QuotaLimit(name="total", tokens=50_000_000),                        # 累计，永不重置
)))
```

`window_seconds` 是关键字段：

| 值 | 含义 |
|---|---|
| `None` | **累计**，永不重置（总预算） |
| 正数 | 滑动窗口（日/小时/分钟） |

同一主体可以挂多条限额，**任一超限就拒**。`name` 必须唯一——同名会共用一个账本桶，
两条不同阈值的限额互相污染，表现是「明明没超却拒了」：

```python
QuotaGrant(limits=(QuotaLimit(name="daily", tokens=100),
                   QuotaLimit(name="daily", tokens=500)))
# ValueError: QuotaGrant 内 limit 名重复：'daily'
```

空 `QuotaGrant` 表示**只计量不拦截**——先上线看用量，再定阈值，这是合理的第一步。

按租户/按用户分级时实现自己的 `QuotaPolicy`（协议只有一个方法 `grant_for(principal)`）。

## 14.5 两个「静默失效」，框架替你挡住了

这是本章最该记住的部分，两个都是配置错但**不报错**的经典形态：

**其一：配额策略给了但没给账本。**

```python
gw = ModelGateway(routes=..., quota_policy=StaticQuotaPolicy(grant))   # 没传 ledger
```

如果框架在这里什么都不做，结果是：运维配了限额，线上却不生效，**而且没有任何报错**。
所以框架自动建一个 `MemoryQuotaLedger`——策略一旦给了，就必然生效。

代价要清楚：内存账本**重启就清零**，多副本之间不共享。生产上必须换成数据库/Redis 实现
的 `QuotaLedger`，否则「重启即重置额度」又是一次静默失效。

**其二：路由名重复。**

```python
ModelGateway([ModelRoute("smart", p1), ModelRoute("smart", p2)])
# ValueError: 路由名重复：'smart'
```

允许静默覆盖的话，「`smart` 到底指向哪个 provider」取决于装配顺序——排查时只能靠猜，
而且不同副本的装配顺序可能不同。

## 14.6 失败也要留痕

```python
response = await gw.ainvoke(principal, "smart", messages)
```

内部对异常的处理是「**先记账再抛出**」：

```python
except BaseException:
    self._settle(principal, route, Usage(), started=started, ok=False)
    raise
```

理由：如果不记，**「某个路由总在报错」在 meter 上完全看不出来**——你只会看到用量偏低，
而不会想到是失败被吞了。实测：

```
失败留痕: [('flaky', False, 0)]
```

`ok=False` 就是这一条。失败调用 token 是 0，但**次数**记上了，这才是排查要的。

## 14.7 验证

配额打满后被拒（每调用 30 token，上限 90）：

```
第 1 次 ok | used=30/90 remaining=60
第 2 次 ok | used=60/90 remaining=30
第 3 次 ok | used=90/90 remaining=0
第 4 次被拒: QuotaExceededError | quota_exceeded: 主体 'alice' 超出配额 'daily'：已用 90 / 上限 90 token
```

三条可读的信息：**哪个主体**（alice）、**哪一档**（daily）、**具体数字**（90/90）。
少任何一个，值班的人都要去翻配置。

注意一个真实行为：**配额在准入时只看「当前已用量」，不预估本次要花多少**。换成上限 100
再跑一遍就看得很清楚：

```
第 1 次 放行 | used=30/100
第 2 次 放行 | used=60/100
第 3 次 放行 | used=90/100
第 4 次 放行 | used=120/100     ← 放行了，但跑完超了 20
第 5 次 拒绝 | quota_exceeded: 主体 'alice' 超出配额 'daily'：已用 120 / 上限 100 token
```

第 4 次准入时 `used=90 < 100`，所以放行；跑完才发现到了 120。也就是说**最多会超出一次
调用的量**。

这不是 bug，是唯一的可行语义：要「绝不超」就得在调用前预估本次 token 数，而那个数字
（尤其输出长度）根本估不准。所以配额的定位是**限速闸，不是精确扣款**——精确扣款靠结算后
的账本和月度对账。

实践含义：**把限额设成真实预算的 80%~90%**，留出「最后一次超调」的空间。

## 14.8 对账：同一件事不能被记两次

`Meter` 的 `recorder`（外部落库）必须**幂等或容忍重复**——重试路径上同一事件可能被写两次。
这条写在接口注释里，不是可选项。

两个配套决定：

| 参数 | 含义 |
|---|---|
| `max_events=0`（默认） | 只聚合不留明细，最省内存 |
| `max_events=N` | 留最近 N 条明细，用 `history()` 读 |

默认不留明细是有意的：全量留明细在高流量下会吃掉大量内存，而且真正做审计应该落库而不是
堆在内存里。要查明细就配 `recorder`。

另外：**`Meter` 一个 app 一份，不要用模块级全局实例**。一进程多 app 时会互相串账。

## 14.9 账单要能回答的四个问题

上线前拿这四条自测：

1. 这个月**某个租户**花了多少？（按 tenant 聚合）
2. **哪个模型**最贵？（按 name 聚合）
3. 昨天那次**失败**的调用算钱了没？（`ok` 字段）
4. 配额是按**日**还是**总量**算的？（`window_seconds`）

四个都答得上来，才叫有账单；只有第 1 条是「有个总数」，不是账单。

## 14.10 现在你的项目能做什么

- 每个 token 有归属（tenant / user / 模型）；
- 超限在准入时拒，报错带主体、档位、数字；
- 失败调用留痕，能从 meter 看出哪个路由在报错；
- 配额策略给了就一定生效，路由名重复在装配期报错；
- 知道内存账本重启清零、多副本不共享，生产要换实现。

> 🧪 **可以点着看**：`cd workbench && npm run dev` → 「使用方案」→ **⑪ 叠加层：鉴权 / 限流 / 计量 / 策略**

## 下一章

到这里功能齐了，但**所有能力都长在你自己的代码里**。客户要一个「查 Kafka」的工具、
要一套自己的审批流程、要把内部系统接进来——每来一个需求你都要发一次版。下一章做插件。
👉 [15 插件](15-plugins.md)
