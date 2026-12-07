<!-- 本文件由 sdk/workbench/scripts/gen-docs.mjs 从 sdk/workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# session

共 2 项：可用 2。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [并发上限实测](#sessionlimits) | 可用 | 同时借 4 条会话，每条持有 300ms。池的上限是 2，所以结果必然是 2 条成功、2 条等待超时（超时上限 0.2s）。 |
| [会话池（复用）](#sessionpool) | 可用 | 按需借一条会话、用完归还。连借两次拿到的是**同一条**：`created` 不涨、`session_id` 不变。出异常时那条会话被丢弃并关闭，不会回到池里。 |

---

<a id="sessionlimits"></a>

### 并发上限实测

- 标识：`session.limits`
- 状态：**可用**

**是什么。** 同时借 4 条会话，每条持有 300ms。池的上限是 2，所以结果必然是 2 条成功、2 条等待超时（超时上限 0.2s）。

**解决什么。** 「有上限」这件事在串行点击下面永远看不出来——一次只借一条，池永远不会满，面板就会给人一种「上限没用」的错觉。只有真的并发压一下，才能看到它在拦。这也正是池最容易被写错的地方：忘了在创建期间占住名额，或者忘了在工厂失败时归还名额，都会让上限悄悄失效。

**不做什么。** 不做压力测试与长稳（并发数、内存增长、空闲回收曲线属于基准测试）；不做分布式协调（池是进程内的，跨进程要靠配置总连接数）；不保证先到先得（`Condition.notify` 不承诺公平，等太久就该调大上限）。

#### SDK 用法

```python
import concurrent.futures
import time

from apexpilot.adapters.session import PooledSessionProvider, SessionPoolError

pool = PooledSessionProvider(
    factory=lambda: object(),
    max_size=2,
    acquire_timeout=0.2,
)

def borrow(hold: float) -> str:
    try:
        with pool.session():
            time.sleep(hold)        # 占着连接干点活
        return "ok"
    except SessionPoolError:
        return "timeout"

# 池是**同步阻塞**的：等待名额用的是 Condition.wait。所以并发要用线程，
# 不要放进 async 协程里（那会把事件循环卡住 0.2s）。异步框架里用 asyncio.to_thread。
with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
    results = list(executor.map(borrow, [0.3] * 4))

print(sorted(results))   # ['ok', 'ok', 'timeout', 'timeout']
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/session/burst -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"n":4,"hold_ms":300}'
# => {"n":4,"hold_ms":300,"ok":2,"timeout":2,
#     "results":[{"ok":true,"session_id":1,...},{"ok":true,"session_id":2,...},
#                {"ok":false,"error":"等待空闲会话超时（0.2s，上限 2）"}, ...],
#     "idle":2,"in_use":0,"max_size":2,"closed":false}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `n` | `integer` | 否 | 同时借几条（1..8）。要大于上限（2）才能看到超时<br>例：`4` |
| `hold_ms` | `integer` | 否 | 每条持有多少毫秒。持有时间要大于 `acquire_timeout`（0.2s）才会真的等到超时<br>例：`300` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `n` | `integer` | 否 | 实际并发借用的条数 |
| `ok` | `integer` | 否 | 借成功的条数（demo 里等于上限 2） |
| `timeout` | `integer` | 否 | 撞上限后等待超时的条数 |
| `results` | `array<object>` | 否 | 每次借用的结果，失败项带 `error` 原文（含等待时长与上限） |
| `idle` | `integer` | 否 | 全部归还后空闲的会话数 |
| `max_size` | `integer` | 否 | 池的上限，用来对照 ok 是否真的被它卡住 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_401` | 未携带凭证 | 清掉试验台登录态后点击运行 |
| `HTTP_400` | n 或 hold_ms 超出范围（n 必须在 1..8，hold_ms 在 0..5000） | 把 n 填成 20 |

相关：`session.pool`

<a id="sessionpool"></a>

### 会话池（复用）

- 标识：`session.pool`
- 状态：**可用**

**是什么。** 按需借一条会话、用完归还。连借两次拿到的是**同一条**：`created` 不涨、`session_id` 不变。出异常时那条会话被丢弃并关闭，不会回到池里。

**解决什么。** 数据库连接、HTTP 客户端、Redis 连接、浏览器上下文这些东西差异极大，但**骨架一模一样**：有上限、能复用、空闲要收、出错别放回池。不抽出来，每接一个后端就要重写一遍这套状态机，而其中「出错放回池」这一条几乎所有人第一次都会写错——坏连接递给下一个人，表现成偶发的、无法复现的奇怪报错。

**不做什么。** 不做连接健康检查（`ping` 探活属于驱动的事）；不做跨进程共享（池是进程内对象）；不实现具体驱动的连接协议（`factory` 与 `closer` 就是留给宿主的两个口子）。

#### SDK 用法

```python
from apexpilot.adapters.session import PooledSessionProvider

pool = PooledSessionProvider(
    factory=lambda: object(),   # 换成 pymysql.connect / httpx.Client / redis.Redis
    max_size=2,
    idle_timeout=30.0,
    acquire_timeout=0.2,
)

with pool.session() as first:
    pass                        # 借用期间 in_use=1

with pool.session() as second:
    assert second is first      # 归还后被复用，没有新建

print(pool.stats())
# {'idle': 1, 'in_use': 0, 'max_size': 2, 'closed': False}
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/session/borrow -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"hold_ms":0}'
# => {"session_id":1,"hits":1,"reused":false,"created":1,"idle":0,"in_use":1,...}

# 再借一次：session_id 不变、created 仍是 1、reused 变 true —— 这就是复用
curl -s -X POST localhost:8000/session/borrow -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"hold_ms":0}'
# => {"session_id":1,"hits":2,"reused":true,"created":1,...}

curl -s localhost:8000/session/stats -H "authorization: Bearer $TOKEN"
# => {"idle":1,"in_use":0,"max_size":2,"closed":false,"created":1,"borrowed":2}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `hold_ms` | `integer` | 否 | 每次借用持有多少毫秒，0 表示立刻归还。用来模拟「连接被占用了一会儿」<br>例：`0` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `session_id` | `integer` | 否 | 这条会话的编号。两次借用相同则是复用 |
| `hits` | `integer` | 否 | 这条会话累计被借过几次 |
| `reused` | `boolean` | 否 | 本次借到的是不是已有会话（hits > 1） |
| `created` | `integer` | 否 | 池累计创建过多少条会话。复用生效时它不涨 |
| `idle` | `integer` | 否 | 此刻空闲可复用的会话数 |
| `in_use` | `integer` | 否 | 此刻正在被持有的会话数（含本次借用的这一条） |
| `duration_ms` | `float` | 否 | 本次借用的总耗时（含工厂创建，所以第一次会明显更大） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_401` | 未携带凭证 | 清掉试验台登录态后点击运行 |
| `SESSION_POOL_BUSY` | 等待空闲会话超时（池占满） | 在另一个窗口连续调用借用（上限 2 条）后再点运行 |

相关：`session.limits`
