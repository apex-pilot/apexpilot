# 06 身份、租户、限流

## 本章目标

让服务知道**谁在调**、**他属于哪个租户**、**他还能调几次**。

第 5 章的 `/chat` 任何人裸调都能用，而且所有调用记在同一个主体上——配额、审计、账单全部
失效。这一章把这三件事补上，并且**在路由之前**完成，因为 handler 里补不了。

**本章结束你有**：无 token 401、跨租户被拒、超额 429 的多租户服务。

---

## 6.1 token → Claims → Principal

```
Authorization: Bearer <jwt>
        ↓ HmacTokenVerifier.verify()
     Claims(subject_id, tenant_id, scopes, expires_at)
        ↓ AuthGateway.authenticate()
   Principal(subject_id, tenant_id, scopes, is_anonymous)
        ↓
   request.principal
```

两个类型讲的是同一件事，字段名刻意对齐（都是 `*_id` 后缀），避免在
`claims.subject` 和 `principal.subject_id` 之间反复确认。

**`sign_token` 只用于开发与测试**：

```python
from apexpilot.gateway.auth import sign_token

token = sign_token(
    SECRET,
    subject="alice",
    tenant="acme",
    scopes=["chat"],
    expires_in=3600,
)
```

生产环境令牌由 IDP 签发，SDK 只负责验。这个函数存在只是为了让你本地联调不必自己写一遍
JWT 编码——那类手写实现十有八九会漏掉 `alg` 或时间字段。

它还会**拒绝短密钥**：`secret` 少于 16 字节直接 `ValueError`（HS256 的短密钥可被离线爆破）。
这不是麻烦，是提醒你把密钥从 `"s"` 换成真随机串。

## 6.2 接上认证：一个参数

```python
from apexpilot.gateway.auth import AuthGateway, HmacTokenVerifier, RateLimit
from apexpilot.adapters.http import create_asgi_app

auth = AuthGateway(
    HmacTokenVerifier(os.environ["OPSPILOT_SECRET"]),
    rate_limit=RateLimit(capacity=5, refill_per_second=1.0),
)

asgi = create_asgi_app(
    router=router,
    auth=auth,
    state=core.ctx,
    public_paths=("/healthz", "/auth/dev-token"),   # 这两个不走认证
)
```

认证发生在**路由之前**，所以：

- handler 里 `request.principal` 一定有值（`public_paths` 里除外）；
- handler 里判 `principal is None` 通常说明你把业务端点加进白名单了，不是「正常情况」；
- 失败直接 401、限额直接 429，业务代码一行都不用写这些分支。

`public_paths` 只放两类：探活（`/healthz`，K8s 会一直调）和签发令牌的端点（否则先有鸡还是
先有蛋）。

## 6.3 两种限流，别混

SDK 里有两个「限流」，管的事不一样：

| | `AuthGateway(rate_limit=...)` | `RateLimitService` + `RateRule` |
|---|---|---|
| 在哪一层 | 认证层，**路由前** | 业务层，宿主自己调 |
| 粒度 | 一个桶，按 subject（无凭证时按 IP） | 按**路径前缀** + 按主体/租户/IP/路由分桶 |
| 适合 | 「这个调用方太频繁了」 | 「`/chat` 一次算 5 个令牌，`/healthz` 不算」 |
| 单次消耗 | 固定 1 | `cost=` 可设加权（模型接口更贵） |

先用前者把基本盘挡住，等出现「不同端点不同成本」的需求再上后者。

已验证的行为（`capacity=2`，连发 4 次）：

```
[200, 200, 429, 429]
```

第 3 次开始 429。注意**令牌桶按请求计，不按成功计**——即使请求后面因为别的理由失败，
令牌也已经消耗掉了。

细粒度规则长这样（第 14 章按用量计费时还会用到）：

```python
from apexpilot.gateway.ratelimit import RateLimit, RateLimitService, RateRule

limiter = RateLimitService(
    default=RateLimit(capacity=20, refill_per_second=5.0),     # 兜底
    rules=(
        RateRule(name="chat", limit=RateLimit(capacity=5, refill_per_second=0.5),
                 cost=5.0, key="principal", routes=("/chat",)),   # 模型接口，一次算 5 个
        RateRule(name="admin", limit=RateLimit(capacity=2, refill_per_second=0.1),
                 key="tenant", routes=("/admin",)),
    ),
)
```

`key="tenant"` 意味着**按租户共享一个桶**（一个客户的所有人加起来），这是给管理端点用的
——防止某个租户的整体行为（比如批量脚本）把平台打挂。

## 6.4 多租户：租户从哪来

```python
from apexpilot.gateway.tenant import Tenant, TenantResolver, TenantService

tenants = TenantService(
    resolver=TenantResolver(
        header="x-tenant-id",
        allow_header=False,     # 只认凭证里的租户
    ),
    required=True,              # 解析不出就拒，不落到默认租户
)
tenants.register(Tenant(tenant_id="acme", name="Acme 公司"))
tenants.register(Tenant(tenant_id="globex", name="Globex 公司"))
```

⚠️ **`TenantService` 的第一个位置参数是 `store`，不是 `resolver`**：

```python
TenantService(TenantResolver(...))                       # ✗ AttributeError: 'TenantResolver' object has no attribute 'save'
TenantService(resolver=TenantResolver(...))              # ✓
```

`resolver` 是关键字参数。写成位置参数时不会在构造期报错，而是等到第一次
`register()`／`resolve()` 才炸——所以它值得单独记一笔。

解析优先级：**凭证 > 请求头 > 域名 > 默认**。三个开关的含义：

| 参数 | 默认 | 该不该开 |
|---|---|---|
| `allow_header` | `True` | 多租户 SaaS **关掉**：头可以伪造，一律以凭证为准少一条攻击面 |
| `trust_host` | `False` | 保持关：域名由反代决定，反代配错会把所有人解析到同一个租户 |
| `default_tenant` | `None` | 多租户**不要配**：它把「忘了带租户」静默变成「落进默认租户」 |

`resolve()` 返回的是 `Tenant` **实体**（含 `name`、`plan`、`status`），来源信息只在错误
信息里给出来：

```
TenantRequiredError: 请求没有租户上下文：凭证里没有 tenant_id，也没有 'x-tenant-id' 请求头
TenantUnknownError: 租户 'nope' 不存在（来源：token）
```

`来源：token` 这一句是排障的关键——「为什么请求落到了这个租户」通常是第一个问题。

**未知租户不回退默认值**，直接 `TenantUnknownError`。静默回退等于把「写错租户」变成
「读写别家数据」，是不可回收的错误。

`resolve()` 不做自动注入，需要在 handler 里调，或者用 `attach(state, ...)` 写进
`scope.state`：

```python
async def chat(request):
    tenant = tenants.resolve(
        principal=request.principal,
        headers=dict(request.headers),
    )
    ...   # 之后的读写都带 tenant.tenant_id
```

## 6.5 越权：三条内置规则

```python
from apexpilot.kernel.policy_rules import DenyAnonymous, RequireScope, TenantMatch

policy = core.ctx.policy            # create_app 已经建好一个 PolicyEngine
policy.add_rule(DenyAnonymous())    # 匿名主体直接拒
policy.add_rule(RequireScope("chat"))
policy.add_rule(TenantMatch())      # 资源归属租户 == 主体租户
```

规则是**「与」语义**：三条都过才放行。

关键在于 `TenantMatch` 需要知道「这个资源属于哪个租户」，所以 `Action` 必须带
`context`：

```python
from apexpilot.kernel.policy import Action

policy.evaluate(
    alice,
    Action("doc", "read", context={"resource_tenant": "acme"}),
)
```

四种情况的真实结果（已验证）：

| 场景 | `allowed` | `policy_name` |
|---|---|---|
| 同租户（acme 读 acme） | `True` | `deny_anonymous、require_scope、tenant_match` |
| 跨租户（acme 读 globex） | `False` | `tenant_match` |
| **忘了填 `resource_tenant`** | `False` | `tenant_match` |
| scope 不足 | `False` | `require_scope` |

第三行是最容易踩的：**`context` 里没这个字段时直接拒绝，不是放行**。因为「调用方忘了填」
和「已确认它属于我」在数据上无法区分，fail-closed 是唯一安全的方向。拒绝理由会点明缺什么
字段，不会给你一句含糊的「无权限」。

注意 `policy_name` 的两种形态：通过时是**三条规则名的拼接**，失败时是**导致失败的那一条**。
所以判断「为什么被拒」看它，判断「是否通过」看 `allowed`——别用 `policy_name` 判通过，
也别忘了 `PolicyEngine` 默认是拒绝，`allowed=False` 本身并不说明是哪条规则挡的。

## 6.6 装配全貌

```python
# opspilot/app.py
from apexpilot.adapters.http import (
    AuditMiddleware, IdempotencyMiddleware, MiddlewareChain, Response, Router,
    TraceContextMiddleware, UnifiedResponseMiddleware, create_asgi_app,
)
from apexpilot.gateway.auth import AuthGateway, HmacTokenVerifier, RateLimit, sign_token
from apexpilot.gateway.tenant import Tenant, TenantResolver, TenantService
from apexpilot.kernel import create_app

from opspilot.settings import load_settings

SECRET = os.environ["OPSPILOT_SECRET"]

core = create_app(load_settings())
core.startup()

tenants = TenantService(
    resolver=TenantResolver(allow_header=False),
    required=True,
)
tenants.register(Tenant(tenant_id="acme", name="Acme 公司"))

router = Router()


async def healthz(request):
    return Response.json({"status": "ok"})


async def dev_token(request):
    """开发期签发令牌。生产删掉这个端点。"""
    body = request.json() or {}
    return Response.json({
        "access_token": sign_token(
            SECRET,
            subject=body.get("sub", "alice"),
            tenant=body.get("tenant"),
            scopes=body.get("scopes", ["chat"]),
        )
    })


async def chat(request):
    tenant = tenants.resolve(principal=request.principal, headers=dict(request.headers))
    body = request.json() or {}
    text = str(body.get("message") or "").strip()
    if not text:
        return Response.error(400, "bad_request", "message 不能为空")
    agent = build_triage_agent(ScriptedProvider())
    result = await agent.run([Message.user(text)])
    return Response.json({"reply": result.message.text, "tenant": tenant.tenant_id})


router.get("/healthz", healthz)
router.post("/auth/dev-token", dev_token)
router.post("/chat", chat)

base = create_asgi_app(
    router=router,
    auth=AuthGateway(HmacTokenVerifier(SECRET), rate_limit=RateLimit(capacity=5, refill_per_second=1.0)),
    state=core.ctx,
    public_paths=("/healthz", "/auth/dev-token"),
)

asgi = MiddlewareChain(base, [
    TraceContextMiddleware(),
    IdempotencyMiddleware(),
    AuditMiddleware(),
    UnifiedResponseMiddleware(paths={"/chat"}),
])
```

## 6.7 验证

```bash
# 1) 没有凭证
curl -s -o /dev/null -w '%{http_code}\n' -X POST localhost:8000/chat \
  -H 'content-type: application/json' -d '{"message":"x"}'
# => 401

# 2) 拿一个令牌（生产环境这一步换成你的 IDP）
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token -H 'content-type: application/json' \
  -d '{"sub":"alice","tenant":"acme","scopes":["chat"]}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# 3) 带着身份调
curl -s -X POST localhost:8000/chat -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"message":"api 还活着吗"}'
# => {"reply": "...", "tenant": "acme"}

# 4) 连打，看限流
for i in 1 2 3 4; do curl -s -o /dev/null -w "%{http_code} " -X POST localhost:8000/chat \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' -d '{"message":"ping"}'; done; echo
```

真实结果（`capacity=2` 的配置）：

```
200 200 429 429
```

租户的三种情况：

```
有租户      → acme
无租户      → TenantRequiredError: tenant_required: 请求没有租户上下文：凭证里没有 tenant_id，也没有 'x-tenant-id' 请求头
未知租户    → TenantUnknownError: tenant_unknown: 租户 'nope' 不存在（来源：token）
```

## 6.8 换成自家的认证（生产做法）

上面用 `HmacTokenVerifier` 是为了让教程不依赖外部服务。生产里把 verifier 换掉即可——
SDK 只要一个 `verify(token) -> Claims`，不关心 token 是 JWT、session 还是 introspection 接口。

最常见的一条路是 RS256 + JWKS（公钥轮换不用重启）：

```python
# 宿主自己装 PyJWT：它属于你的依赖，不是 SDK 的（SDK 零第三方依赖）
import jwt
from apexpilot.adapters.http import create_asgi_app
from apexpilot.gateway.auth import AuthGateway, Claims, RateLimit


class MyJwtVerifier:                      # 结构上满足 TokenVerifier Protocol，无需继承
    def __init__(self, jwks_url: str, audience: str) -> None:
        self._jwks = jwt.PyJWKClient(jwks_url)   # 自带缓存，按 kid 选公钥
        self._audience = audience

    def verify(self, token: str) -> Claims:
        key = self._jwks.get_signing_key_from_jwt(token).key
        payload = jwt.decode(token, key, algorithms=["RS256"], audience=self._audience)
        return Claims(
            subject_id=payload["sub"],                              # 必填
            tenant_id=payload.get("org_id"),                        # 多租户才有
            scopes=frozenset(payload.get("scope", "").split()),
            expires_at=payload.get("exp"),
        )


gateway = AuthGateway(
    MyJwtVerifier(JWKS_URL, "apexpilot-api"),
    rate_limit=RateLimit(capacity=60, refill_per_second=1.0),
)
app = create_asgi_app(router=router, auth=gateway, public_paths=("/healthz",))
```

三个容易踩的点：

- `expires_at` **不会被 `AuthGateway` 再校验一次**——过期判定必须在 `verify` 里做
  （`jwt.decode` 默认会做），拿不到就抛 `ExpiredTokenError`。各家对"过期"的定义不同
  （有的看 `nbf`，有的容忍时钟偏移），在这一层统一反而会挡住正确实现。
- 换 **OAuth introspection / 自家 session 接口**时形状一样：`verify` 里发一次请求换 `Claims`。
  但一定给那次调用设**短超时**，并把它自己的失败映射成 `InvalidTokenError`——否则认证接口
  挂了会表现为「整个 API 500」而不是「一律 401」。
- 上游 Ingress / API 网关**已经验过签**时，不要再加 `IdentityMiddleware`：两边都装就是
  验两次签、扣两次限流额度。`AuthGateway` 靠 `request.principal is None` 自动跳过。

scope 判定是独立一步，不自动发生：handler 里
`AuthGateway.require_scope(request.principal, "model:invoke")`，缺 scope 抛 `InsufficientScopeError`。

## 6.9 现在你的项目能做什么

- 无凭证 401，凭证无效 401，都不进业务代码；
- 每次调用都带 `subject_id` 和 `tenant_id`，后面的配额、审计、账单都有归属；
- 租户解析不出就拒，不会静默落到默认租户；
- 基本限流在认证层就挡住，不用等业务跑完。

> 🧪 **可以点着看**：`cd workbench && npm run dev` → 「使用方案」→ **⑪ 叠加层：鉴权 / 限流 / 计量 / 策略**

## 下一章

现在 agent 只认**当前这一轮对话**：客户说「昨天那个问题又出现了」，它完全不知道指什么；
客户上传了运维手册，它也没读过。下一章加知识库和记忆，让它查得到、也记得住。
👉 [07 知识与记忆](07-knowledge.md)
