<!-- 本文件由 sdk/workbench/scripts/gen-docs.mjs 从 sdk/workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# connector

共 2 项：可用 2。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [出站投递与熔断](#connectordeliver) | 可用 | 按通道投递一条消息。对方连续失败到阈值就**熔断**：之后一段时间内直接拒绝（`circuit_open`，`attempts=0`），到期放一个探针试探，成功即恢复。凭证在投递前由 `CredentialProvider` 现取，不进消息体。 |
| [入站幂等](#connectoringest) | 可用 | 把外部通道的一条消息收成统一模型，并按 `(channel, external_id)` 去重。同一个 id 再投一次返回 `duplicate=true`，HTTP 仍是 200。 |

---

<a id="connectordeliver"></a>

### 出站投递与熔断

- 标识：`connector.deliver`
- 状态：**可用**

**是什么。** 按通道投递一条消息。对方连续失败到阈值就**熔断**：之后一段时间内直接拒绝（`circuit_open`，`attempts=0`），到期放一个探针试探，成功即恢复。凭证在投递前由 `CredentialProvider` 现取，不进消息体。

**解决什么。** 两个「不这样写就会出事」的点。其一，对方挂了还继续打，就是把配额和连接池烧在必然失败的请求上，还把上游拖慢——熔断是唯一的刹车。其二，凭证不能放进消息对象：消息会被序列化、打日志、写检查点、在调试时回显给模型，token 放进去等于在这四个地方各泄露一次。所以凭证是「发请求前现取」，失败归为 `credential` 一类，与网络故障分开展示——换密钥和查网络是两个完全不同的动作。

**不做什么。** 不做自动重试（重试与幂等绑定，而幂等是通道侧的能力，有的通道重发会产生两条）；不做入站签名校验；不做限流（属于网关治理）；不做附件上传下载（只传引用，SDK 不碰字节）。

#### SDK 用法

```python
import asyncio

from apexpilot.gateway.tool_bridge.credentials import StaticCredentials
from apexpilot.modules.connector import (
    CircuitBreaker,
    ConnectorService,
    EchoChannel,
    OutboundMessage,
)

service = ConnectorService(circuit=CircuitBreaker(failure_threshold=3, open_seconds=30.0))
channel = EchoChannel("echo")
service.register(channel, credentials=StaticCredentials({"authorization": "Bearer demo"}))

# 正常投递：拿到通道侧 id
print(asyncio.run(service.deliver("echo", OutboundMessage(text="收到"))))
# DeliveryResult(ok=True, channel='echo', external_id='echo-1', attempts=1, ...)

# 让通道故障三次：第三次之后熔断打开
channel.fail = True
for _ in range(3):
    asyncio.run(service.deliver("echo", OutboundMessage(text="hi")))

blocked = asyncio.run(service.deliver("echo", OutboundMessage(text="hi")))
print(blocked.ok, blocked.attempts, blocked.error_code)
# False 0 circuit_open —— attempts=0 说明请求根本没发出去
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/connector/send -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"text":"收到"}'
# => {"ok":true,"channel":"echo","external_id":"echo-1","attempts":1,"circuit":"closed",...}

# 连投三次失败（demo 的阈值是 3 次 / 5 秒）
for i in 1 2 3; do
  curl -s -X POST localhost:8000/connector/send -H "authorization: Bearer $TOKEN" \
    -H 'content-type: application/json' -d '{"text":"hi","fail":true}' >/dev/null
done

curl -s -X POST localhost:8000/connector/send -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"text":"hi","fail":true}'
# => {"ok":false,"attempts":0,"error_code":"circuit_open","circuit":"open",...}

# 复位（换好密钥不必等满 5 秒）
curl -s -X POST localhost:8000/connector/reset -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{}'
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `text` | `string` | 否 | 消息正文。与附件都为空时会被拒<br>例：`"收到"` |
| `times` | `integer` | 否 | 连续投几次（1..8）。要大于熔断阈值（demo 里是 3）才能看到 circuit_open<br>例：`4` |
| `fail` | `boolean` | 否 | 让通道抛错，用来演示熔断打开。打开后 `attempts` 变 0<br>例：`true` |
| `reset_first` | `boolean` | 否 | 投递前先复位熔断（默认 true，保证每次点击都能完整看到 closed → open）<br>例：`true` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `ok` | `boolean` | 否 | 本次是否投递成功 |
| `external_id` | `string` | 否 | 通道侧返回的消息 id；失败或未发出时为 null |
| `attempts` | `integer` | 否 | 真正调了几次通道。**0 表示熔断挡住了，请求没发出去** |
| `error_code` | `string` | 否 | circuit_open / credential / channel_error；成功时为 null |
| `error` | `string` | 否 | 原始异常文本（代号给人分类，原文给排障） |
| `circuit` | `string` | 否 | 投递结束时的熔断状态快照（closed / open / half_open） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_401` | 未携带凭证 | 清掉试验台登录态后点击运行 |
| `HTTP_400` | 通道未注册（通道名拼错） | 把 channel 填成 nope |
| `circuit_open` | 熔断打开中，请求被拒（不是 HTTP 错误，是投递结果的一种） | 勾上 fail 连点 4 次 |

相关：`connector.ingest`

<a id="connectoringest"></a>

### 入站幂等

- 标识：`connector.ingest`
- 状态：**可用**

**是什么。** 把外部通道的一条消息收成统一模型，并按 `(channel, external_id)` 去重。同一个 id 再投一次返回 `duplicate=true`，HTTP 仍是 200。

**解决什么。** Webhook 重试是常态——我们处理慢，发送方就重发，同一条消息会来第二次。不去重就是同一句话被处理两遍：重复回复、重复扣费、重复建任务。而这类故障在日志里看起来像「用户说了两次」，几乎无法从现象反推原因。反过来，重复投递**报错**也不行：那会让发送方认为失败而继续重试，形成重试风暴。

**不做什么。** 不做入站签名校验（签名算法逐家不同且需要原始 body，由宿主 HTTP 层验完再交给 receive）；不做消息持久化与重放（事件总线已有 store 与 replay）；不做「帮调用方生成 external_id」——生成的 id 每次都不一样，去重永远不生效，比不实现更糟。

#### SDK 用法

```python
from apexpilot.modules.connector import ConnectorService, InboundMessage

service = ConnectorService()

message = InboundMessage(
    channel="webhook",          # 哪家通道
    external_id="evt-9001",     # 通道内唯一 id；重试时必须相同
    sender="alice",
    text="帮我把这份报表发出去",
)

first = service.receive(message)
print(first.accepted, first.duplicate)   # True False

# 发送方超时重发：同一条消息又来一次
second = service.receive(message)
print(second.accepted, second.duplicate)  # False True
print(second.first_seen_at is not None)   # True（首次时间，用于排障）
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/connector/inbound -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"channel":"echo","external_id":"m-1","sender":"alice","text":"在吗"}'
# => {"accepted":true,"duplicate":false,"key":"echo:m-1","first_seen_at":null,...}

# 同一条再投一次（模拟发送方重试）
curl -s -X POST localhost:8000/connector/inbound -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"channel":"echo","external_id":"m-1","sender":"alice","text":"在吗"}'
# => {"accepted":false,"duplicate":true,"key":"echo:m-1","first_seen_at":1786...}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `external_id` | `string` | 是 | 通道内唯一 id。**重试时必须相同**，它是幂等的唯一依据；留空会被 400 拒掉<br>例：`"m-1"` |
| `sender` | `string` | 否 | 发送者标识<br>例：`"alice"` |
| `text` | `string` | 否 | 消息正文。与附件都为空时会被拒（没内容的消息不是消息）<br>例：`"在吗"` |
| `channel` | `string` | 否 | 通道标识，默认 echo。不同通道的同名 id 不算重复<br>例：`"echo"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `accepted` | `boolean` | 否 | 是否是首次收到（false 表示重复） |
| `duplicate` | `boolean` | 否 | 是否重复投递。**这是正常结果，不是错误** |
| `key` | `string` | 否 | 实际使用的去重键 `channel:external_id` |
| `first_seen_at` | `float` | 否 | 首次收到的时间（epoch 秒）；仅 duplicate 时有值 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_400` | 缺 external_id / 缺 channel / text 与附件都为空 | 把 external_id 留空后点击运行 |
| `HTTP_401` | 未携带凭证 | 清掉试验台登录态后点击运行 |

相关：`connector.deliver`
