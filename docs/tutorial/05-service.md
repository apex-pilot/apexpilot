# 05 变成服务

## 本章目标

把第 4 章的 `handle()` 变成一个能被 curl 调的服务，并且加三件上线必需的东西：
**统一响应、请求追踪、幂等**。

**本章结束你有**：`POST /chat` 能返回结构化响应；同一请求重发不会重复执行；每个响应都带
可追溯的 trace。

---

## 5.1 一个端点

```python
# opspilot/app.py
from apexpilot.adapters.http import Response, Router, create_asgi_app
from apexpilot.agentkit.message import Message

from opspilot.agents.triage import build_triage_agent
from opspilot.providers import ScriptedProvider

router = Router()


async def chat(request):
    body = request.json() or {}
    text = str(body.get("message") or "").strip()
    if not text:
        return Response.error(400, "bad_request", "message 不能为空")

    agent = build_triage_agent(ScriptedProvider())
    result = await agent.run([Message.user(text)])
    return Response.json({"reply": result.message.text, "steps": result.steps})


router.post("/chat", chat)
```

三条硬规则（第 1 章提过，这里开始真正踩到）：

- `router.post(path, handler)` 是**两参数方法**，不是装饰器；
- handler 必须返回 `Response`，返回 dict 会 `TypeError`；
- `request.json()` 在 body 为空时返回 `None`，别假设它一定是 dict。

## 5.2 统一响应：前端只解一层

现在 `/chat` 返回 `{"reply": ..., "steps": ...}`，而错误返回 `{"code": "bad_request", ...}`
——**两个形状**。前端要写两个分支，而且每个新端点都要再判断一次。

套一层 `UnifiedResponseMiddleware` 之后，所有响应变成同一个信封：

```json
{"code": 0, "message": "ok", "data": {"reply": "...", "steps": 2}, "trace_id": "..."}
```

两条约定值得记住：

| 情形 | `code` | 说明 |
|---|---|---|
| 成功 | 数字 `0` | 前端判 `code === 0` 即可，不用看 HTTP 状态 |
| 失败 | **字符串**错误码（如 `"bad_request"`） | 与 HTTP 状态码并存，前者给程序分支，后者给网关/监控 |

`data` 在失败时是 `null`。别在错误响应里塞半个业务对象——前端拿到 `data` 有值就会当成成功处理。

## 5.3 中间件链：顺序不由你传的顺序决定

```python
from apexpilot.adapters.http import (
    AuditMiddleware, IdempotencyMiddleware, MiddlewareChain,
    TraceContextMiddleware, UnifiedResponseMiddleware, create_asgi_app,
)

base = create_asgi_app(router=router, state=app.ctx, public_paths=("/healthz",))

asgi = MiddlewareChain(
    base,
    [
        TraceContextMiddleware(),        # 生成/透传 x-trace-id，回写响应头
        IdempotencyMiddleware(),         # 同键只执行一次
        AuditMiddleware(),               # 审计：谁、什么时候、调了什么
        UnifiedResponseMiddleware(paths={"/chat"}),   # 把响应包成信封
    ],
)
```

**顺序由每个中间件自己的 `layer` 决定，不按传入顺序**——这是刻意的。中间件顺序错了
（比如幂等排在身份之前，就拿不到 subject）症状极其隐蔽：功能看起来正常，只是某些请求
偶发串号。所以顺序写在类型里，改不了。

| 中间件 | 管什么 | 关键细节 |
|---|---|---|
| `TraceContextMiddleware` | `x-trace-id` 生成/透传，回写响应头 | 缺失时用 `x-request-id` 兜底（反代常只注入后者） |
| `IdempotencyMiddleware` | 同 `Idempotency-Key` 只执行一次 | 只认显式头，不拿 body 哈希兜底 |
| `AuditMiddleware` | 记录调用方与被调端点 | 排在 Identity 之后才能拿到 subject |
| `UnifiedResponseMiddleware` | 统一信封 | `paths=` 只对指定路径生效，别把 SSE 端点包进去 |

最后一条要强调：**流式端点（SSE）不能被统一响应包住**——包住就等于把它攒成一次性响应。
第 11 章加推送端点时，`paths` 里不要包含它。

## 5.4 幂等：为什么 `POST /chat` 需要它

模型调用要花钱、要几秒。用户双击、网关超时重试、前端自动重发，都会把同一个问题问三遍
——三份账单。

`IdempotencyMiddleware` 的规则：

- 只认**显式** `Idempotency-Key` 头。不拿 body 哈希兜底：body 哈希要先读完整个请求体，
  读完就得替下游重放 `receive`，一旦重放有偏差，下游看到半个 body，故障现场几乎无法还原；
- 重放时响应头带 `x-idempotent-replay: true`，客户端能区分「新结果」和「重放」；
- **键里带凭证指纹**：只用 `(method, path, key)` 会让两个用户撞同一个键、拿到对方的响应。
  条目里存授权头摘要，不一致就不重放——既不越权，也不需要提前知道 subject；
- **流式响应不缓存**：SSE 请求照常执行，只是不进入表。

一个必须理解的细节：**重放的是业务响应，信封里的 `trace_id` 仍然是本次请求的**。

```
第一次  trace: 076d28a2...  replay: (无)
第二次  trace: 1dc25f55...  replay: true     ← data 相同，trace 不同
```

这是对的：trace 标识「这一次请求」，不是「这一次业务」。排障时你要能顺着第二次的 trace
一路查到「它命中了幂等表」，如果两次 trace 相同就丢了这条线索。

## 5.5 `request` 上有什么

| 属性 | 内容 |
|---|---|
| `request.json()` | 解析后的 body（空 body 为 `None`） |
| `request.params` | 路径参数（`/chat/{id}` 里的 `id`） |
| `request.query` | query string |
| `request.principal` | 身份（第 6 章；`public_paths` 里为 `None`） |
| `request.app_state` | `create_asgi_app(state=...)` 传进来的对象，这里是 `app.ctx` |

## 5.6 验证

```bash
curl -s -X POST localhost:8000/chat -H 'content-type: application/json' \
  -d '{"message":"api 还活着吗"}'
```

```json
{"code": 0, "message": "ok", "data": {"reply": "api 服务在运行（已运行 72 小时）。", "steps": 2}, "trace_id": "a07bfe34..."}
```

幂等（同一个 key 连发两次）：

```bash
K=$(uuidgen)
curl -s -i -X POST localhost:8000/chat -H "idempotency-key: $K" \
  -H 'content-type: application/json' -d '{"message":"api 还活着吗"}' | grep -i replay
# 第一次：没有这个头
curl -s -i -X POST localhost:8000/chat -H "idempotency-key: $K" \
  -H 'content-type: application/json' -d '{"message":"api 还活着吗"}' | grep -i replay
# 第二次：x-idempotent-replay: true
```

错误响应也被包进信封：

```json
{"code": "bad_request", "message": "message 不能为空", "data": null, "trace_id": "4e489a97..."}
```

## 5.7 现在你的项目能做什么

- `POST /chat` 可被外部调用，响应形状统一；
- 每个响应都能顺着 `trace_id` 查；
- 重复提交不会重复计费；
- 中间件顺序由框架保证，不会因为装配顺序写错而串号。

> 🧪 **可以点着看**：`cd workbench && npm run dev` → 「使用方案」→ **⑪ 叠加层：鉴权 / 限流 / 计量 / 策略**

## 下一章

现在**任何人都能调这个端点**——没有 token 也行，而且所有人都记在同一个身份上。
下一章加身份、多租户、限流：谁是调用方、他属于哪个租户、他每分钟能调几次。
👉 [06 身份、租户、限流](06-identity.md)
