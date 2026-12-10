<!-- 本文件由 sdk/workbench/scripts/gen-docs.mjs 从 sdk/workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# auth

共 3 项：可用 3。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [签发开发令牌](#authdev-token) | 可用 | 用 sub / tenant / scopes 换一张 HS256 JWT，签发成功后写入试验台登录态，后续所有面板自动带上。 |
| [用量汇总](#authusage) | 可用 | 读 /usage，展示按路由聚合的调用次数、失败数、token 消耗与总耗时。 |
| [查询当前身份](#authwhoami) | 可用 | 带着当前登录态调 /auth/whoami，把服务端认出来的 subject / tenant / scopes 原样显示。认证入口有同步与异步两个：宿主校验要查库（会话撤销、用户状态、角色变更）时用 AsyncAuthGateway + AsyncTokenVerifier，判定顺序与同步版逐条一致（无凭证先过 IP 限流 → 验签 → 按 sub 限流）。 |

---

<a id="authdev-token"></a>

### 签发开发令牌

- 标识：`auth.dev-token`
- 状态：**可用**

**是什么。** 用 sub / tenant / scopes 换一张 HS256 JWT，签发成功后写入试验台登录态，后续所有面板自动带上。

**解决什么。** 认证是所有网关的第一道（ADR-008 规定 Identity 必须先于限流/租户/计量），而它的入口是"先有一张票"。没有这个面板，后面每个需要凭证的功能都得手工去命令行签发再贴进 localStorage——链条一长就没人愿意点第二遍。

**不做什么。** 不做真实登录（用户名密码、OAuth、SSO 都在 IDP 那边）；不在前端验签（验签只在服务端，前端拿到了也没法伪造）；不回显完整 token（面板截图会外流，只给前缀）。

#### SDK 用法

```python
from apexpilot.gateway.auth import HmacTokenVerifier, sign_token

# 真实系统由 IDP 签发，SDK 只负责验。sign_token 是给演示和本地联调用的。
token = sign_token(
    secret=b"demo-secret-at-least-32-bytes-long!!",
    subject="alice",
    tenant="acme",
    scopes=("chat",),
    expires_in=3600,
)

verifier = HmacTokenVerifier(secret=b"demo-secret-at-least-32-bytes-long!!")
claims = verifier.verify(token)
print(claims.subject, claims.tenant, claims.scopes)  # alice acme ('chat',)
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' \
  -d '{"sub":"alice","tenant":"acme","scopes":["chat"]}'
# => {"access_token":"eyJhbGciOiJIUzI1NiIs...","token_type":"Bearer"}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `sub` | `string` | 是 | 主体标识，落到 JWT 的 sub。空值会直接拒绝（空 sub 等于所有人都是同一个人）<br>例：`"alice"` |
| `tenant` | `string` | 否 | 租户标识，落到 JWT 的自定义 claim；不传表示不绑定租户<br>例：`"acme"` |
| `scopes` | `string` | 否 | 权限范围，逗号或空格分隔；留空表示一张没有任何 scope 的票（能过认证，过不了授权）<br>例：`"chat,usage"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `access_token` | `string` | 否 | HS256 JWT。面板上只显示前 24 字符 + 省略号 |
| `token_type` | `string` | 否 | 固定 Bearer |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_400` | 请求体非法（sub 为空、JSON 不合法、body 不是对象） | sub 留空后点击运行 |
| `TOKEN_INVALID` | 服务端密钥不可用（过短或未配置） | 手工把 demo 的 secret 改成 3 个字符后重启 |

相关：`auth.whoami`、`auth.usage`

<a id="authusage"></a>

### 用量汇总

- 标识：`auth.usage`
- 状态：**可用**

**是什么。** 读 /usage，展示按路由聚合的调用次数、失败数、token 消耗与总耗时。

**解决什么。** 计量与认证是两条正交的链路（认证回答"你是谁"，计量回答"你用了多少"），但只有在同一个进程里跑起来才能看到它们真的各自独立工作——面板每点一次，calls 就加一，说明计量挂在了请求链路上而不是摆设。

**不做什么。** 不做计费（计量只累计原始数字，定价策略属于业务层）；不做持久化（demo 的 meter 在内存里，重启归零）；不按时间窗口切片（需要时序库，超出 demo 范围）。

#### SDK 用法

```python
from apexpilot.kernel import Meter

meter = Meter(max_events=10_000)
meter.record_usage("http", "GET /auth/whoami", duration=3.1, ok=True)
meter.record_usage("http", "POST /echo", duration=8.7, ok=False)

totals = meter.totals()
print(totals.calls, totals.failures, totals.total_tokens)

for entry in meter.entries():
    print(entry.name, entry.total.calls)
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# 先制造几次调用，数字才有得看
curl -s localhost:8000/auth/whoami -H "authorization: Bearer $TOKEN" > /dev/null

curl -s localhost:8000/usage -H "authorization: Bearer $TOKEN"
# => {"totals":{"calls":2,...},"by_route":[{"name":"GET /auth/whoami","calls":1},...],"dropped":0}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `token` | `string` | 否 | 留空用试验台登录态；/usage 需要有效凭证<br>例：`"（留空，用登录态）"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `totals.calls` | `integer` | 否 | 累计请求数 |
| `totals.failures` | `integer` | 否 | 其中失败（4xx/5xx）的数量 |
| `totals.tokens` | `integer` | 否 | 累计 token 消耗（demo 里没有模型调用，通常为 0） |
| `by_route` | `array<UsageBucket>` | 否 | 按「方法 + 路由」聚合的明细 |
| `dropped` | `integer` | 否 | 因容量上限被丢弃的样本数；非 0 说明 meter 太小，统计已不完整 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_401` | 未携带凭证或 token 失效 | 清掉登录态后点击运行 |

相关：`auth.dev-token`、`auth.whoami`

<a id="authwhoami"></a>

### 查询当前身份

- 标识：`auth.whoami`
- 状态：**可用**

**是什么。** 带着当前登录态调 /auth/whoami，把服务端认出来的 subject / tenant / scopes 原样显示。认证入口有同步与异步两个：宿主校验要查库（会话撤销、用户状态、角色变更）时用 AsyncAuthGateway + AsyncTokenVerifier，判定顺序与同步版逐条一致（无凭证先过 IP 限流 → 验签 → 按 sub 限流）。

**解决什么。** 这是"认证到底有没有生效"最直接的证据。面板上的身份是**服务端从 token 里解出来的**，不是前端自己填的——两者一致才说明签名、过期、claim 解析整条链都对。

**不做什么。** 不解析 token 内容（前端解码 JWT 只是看 base64，看不出签名对不对，容易给人虚假的安全感）；不缓存身份（缓存了就看不出 token 过期）。

#### SDK 用法

```python
from apexpilot.gateway.auth import AuthGateway, HmacTokenVerifier, RateLimit

# 内部自己建 RateLimiter，外面只给"什么样的限流"这一条策略
gateway = AuthGateway(
    HmacTokenVerifier(secret=SECRET),
    rate_limit=RateLimit(capacity=20, refill_per_second=5.0),
)
# 注意传的是裸 token（header 里 "Bearer " 之后那段），不是整个 Authorization 头

# 宿主的校验要查库时用异步入口（校验器是实现 AsyncTokenVerifier 的对象）：
#   gateway = AsyncAuthGateway(verifier, rate_limit=RateLimit(capacity=20, refill_per_second=5.0))
#   principal = await gateway.authenticate(token, ip=client_ip)
#   匿名可用但额度更少时：await gateway.authenticate_optional(token, ip=client_ip)
#   校验时顺带解析出了宿主对象（如 User）：用 authenticate_claims 一并取回 Claims，
#   避免为了拿它再验一次（再验一次就是又一次查库）。
identity = gateway.authenticate("eyJhbGciOiJIUzI1NiIs...", ip="127.0.0.1")
# 返回的是 kernel.policy.Principal，字段名是 *_id 后缀（与 token 层的 Claims 不同）
print(identity.subject_id, identity.tenant_id, identity.scopes)
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' \
  -d '{"sub":"alice","tenant":"acme","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s localhost:8000/auth/whoami -H "authorization: Bearer $TOKEN"
# => {"subject":"alice","tenant":"acme","scopes":["chat"],"anonymous":false}

# 不带凭证：
curl -s -w ' [%{http_code}]' localhost:8000/auth/whoami
# => {"error":{"code":"missing_credential",...}} [401]
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `token` | `string` | 否 | 留空则用试验台登录态里存的那张；没有任何登录态时后端返回 401<br>例：`"（留空，用登录态）"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `subject` | `string` | 否 | JWT 的 sub |
| `tenant` | `string` | 否 | 租户；未绑定时为 null |
| `scopes` | `array<string>` | 否 | 该主体拥有的权限范围 |
| `anonymous` | `boolean` | 否 | 是否为匿名身份 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_401` | 未携带凭证或 token 无效/过期 | 先不签发 token 直接点运行；或重启 demo（密钥每次启动随机，旧 token 立即失效） |

相关：`auth.dev-token`、`auth.usage`
