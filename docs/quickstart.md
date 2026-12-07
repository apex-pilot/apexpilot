# 快速开始

从零到一个能跑的 agent，约 5 分钟。全程不需要 API Key、不联网。

> 这份文档是**手写**的（其余 API 参考由 manifest 生成）：它讲的是上手路径，
> 不是能力清单。想知道「某个功能现在什么状态」，去 [API 参考总索引](api/index.md)。
>
> **想一路做到一个完整项目？** → [OpsPilot 教程](tutorial/README.md)：17 章顺序主线，
> 最终做出一套多租户运维智能体平台（多智能体编排 / 审批 / 定时巡检 / 计量计费）。
> 本文是按能力查的手册，两边互相指路：教程讲「为什么现在需要它」，这里讲「它有哪些参数
> 和错误码」。

## 先决定：你要哪一种形态

这一步决定后面所有装配（尤其「身份从哪来」），先花 30 秒对号入座：

| 你要什么 | 走哪条路 | 第一步 |
|---|---|---|
| 一个能跑的 agent（暂时不接 HTTP） | `agentkit` | 跳到 [§3](#3-跑起来) `apex init`，这是最快的路 |
| 对外提供 HTTP 服务（认证 / 配额 / 多租户） | `adapters/http` | 先装 `[http]`，再按 [§4](#4-接入鉴权认证) 接 `create_asgi_app(auth=...)` |
| 嵌进已有的 FastAPI 服务 | `adapters/http` 的 router + 中间件 | **不要**跑 `apex init`，直接看 §4、§5 与 `build_default_chain` |

不确定就选第一条：它 5 分钟能跑通，后面加 HTTP 也不用重写业务代码。

## 0 前置

- Python ≥ 3.11
- 有 `uv` 更好（没有就用 `venv` + `pip`，下面给了两套命令）

## 1 安装

```bash
cd sdk

# 用 uv（推荐）
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python -e "./apexpilot-framework[dev]"

# 或者用标准 venv
python3.11 -m venv .venv
./.venv/bin/pip install -e "./apexpilot-framework[dev]"
```

核心包**零第三方依赖**；`[http]` 才装 fastapi，`[dev]` 才装 ruff 与 pytest。

## 2 自检

```bash
./.venv/bin/apex doctor
```

十项检查，**作为使用方只需盯前两项**；其余是框架自检，装对了自然全绿：

| 检查 | 想确认什么 | 谁该看 |
|---|---|---|
| 安装形态 | 是从 `site-packages` 加载，还是在跑仓库源码 | 使用方：交付前必须是 `site-packages` |
| HTTP 能力 `[http]` | 没装 fastapi 时 HTTP 接入不可用 | 使用方：要 HTTP 才需要它 |
| kernel 零依赖 | `apexpilot.kernel` 里有没有混进模块级第三方 import | 框架维护者 |
| ABI 声明 / 保留期审计 | 插件兼容判定的基准是否自洽 | 框架维护者 / 写插件的人 |

有失败项时退出码是 1，可以直接写进 CI。机器可读版本：

```bash
./.venv/bin/apex doctor --json
```

## 3 跑起来

```bash
mkdir hello-apex && cd hello-apex
/path/to/sdk/.venv/bin/apex init .
/path/to/sdk/.venv/bin/python app.py
```

输出类似：

```
回答：已回显。（2 步，工具调用 1 次）
```

这两行就是完整链路：`create_app` 起应用 → `Agent.run` 跑 ReAct 循环 → 模型要求调
`echo` 工具 → 工具执行 → 结果回填 → 模型收尾。中间没有联网，`EchoProvider`
是固定脚本的假模型。

### 接下来按这个顺序走，别跳步

**链路 → 身份 → 模型 → 治理**：

1. 先让 `EchoProvider` 跑通（就是上面那行输出）—— 证明应用能起、循环能走、工具能调；
2. 再接鉴权认证（§4）—— 「谁在调」先定下来，后面每一次调用都带着身份；
3. 然后配置模型（§5）—— 第一次真调用就有主体，能记账、能限流；
4. 最后才接网关的配额 / 计费（§5 末尾的「还要配额与计费」）—— 多一个变量，
   就该在前面几步都稳定之后再加。

反过来做（一上手就配 provider）有个具体代价：真实调用马上要花钱，而你还没有身份；
出了问题既不知道该怀疑供应商协议还是怀疑鉴权，只能从头往回拆。

## 4 接入鉴权认证

### 4.1 先弄清 `create_asgi_app` 是什么

它是一个**装配函数**，不是框架、也不是服务器：把 `Router`（路由表）+ 认证 + 错误映射
拼成一个标准 ASGI 可调用物 `(scope, receive, send)`。产出的东西能直接挂
`uvicorn` / `hypercorn`；demo 里那个 `serve()` 只是零依赖的极简替代，注释就写着
「生产请用 uvicorn」。

它替你做的事（这就是「用了之后它接过去了哪一段」）：

| 它做的 | 说明 |
|---|---|
| 协议适配 | ASGI 消息 ↔ `Request` / `Response`；body 超过 `max_body_bytes`（默认 1MB）返回 **413** |
| **认证在路由之前** | `_dispatch` 第一步就是认证，所以**路由处理器不可能忘记加认证** |
| `public_paths` 白名单 | 内置只有 `/healthz`，再加上你传的那些；其余一律要凭证 |
| 不重复验签 | 上游中间件已把 principal 放进 scope 就跳过（靠 `request.principal is None` 判断） |
| 路由与 405 | 区分「路径不存在」与「方法不支持」（405 带 `Allow` 头） |
| 异常兜底 | 未处理异常交给 `error_mapper`（默认 `map_error`）；认证错误不打堆栈——它是正常业务分支 |
| `request_id` | 每请求生成并回写到响应头，日志与调用方能对上 |

它**不管**三件事：路由注册（`Router` 的事）、scope 判定（`require_scope` 或网关）、业务逻辑。

用它的完整形态：

```python
app = create_asgi_app(
    router=router,
    auth=gateway,                       # 不传就没认证，全部端点裸奔
    public_paths=("/healthz",),
    state=my_context,                   # handler 里用 request.app_state 取
    error_mapper=my_map_error,          # 默认 map_error；demo 的 _map_demo_error 是范例
)
# uvicorn myapp:app —— 它就是个 ASGI callable，server 你来选
```

参数逐个说清（全部是关键字参数）：

| 参数 | 默认 | 说明 |
|---|---|---|
| `router` | 必填 | `Router` 实例（路由表）。它只管**匹配**，注册是你 `router.get/post(...)` 的事 |
| `auth` | `None` | 认证网关（`AuthGateway`）。**不传 = 没有认证，所有端点裸奔** —— 这是默认值，不是安全默认 |
| `public_paths` | `()` | 免凭证路径，与内置的 `/healthz` **合并**（不是覆盖） |
| `max_body_bytes` | `1_000_000` | 请求体上限，超出返回 **413**；传 <1 直接 `ValueError` |
| `state` | `None` | 任意对象，handler 里用 `request.app_state` 取（DB 池、配置、网关实例都可以挂这） |
| `error_mapper` | `None` | 异常 → `Response` 的翻译函数。不传用内置 `map_error`（下表） |
| `middleware` | `None` | 中间件层列表，内部包成 `MiddlewareChain`。**顺序由层自己的 `layer` 决定，不按传入顺序** —— 传错顺序是最容易发生也最难发现的错 |

返回的是 `ApexHttpApp`（有 `middleware` 时是包了链的）；标准 ASGI callable。
注意它**没有 `websocket` 参数**：收到 ws scope 会直接 `RuntimeError`——要 WebSocket 就自己用
`ApexHttpApp(router=..., websocket=...)` 或把它挂在你的 ws 服务旁边。

不传 `error_mapper` 时的默认映射（状态码错了客户端会做错决策，所以这张表是显式的）：

| 异常 | 状态码 | `code` |
|---|---|---|
| `MissingCredentialError` | 401 | `missing_credential` |
| `ExpiredTokenError` | 401 | `expired_token` |
| `InvalidTokenError` | 401 | `invalid_token` |
| `InsufficientScopeError` | 403 | `forbidden` |
| `RateLimitedError` | 429 | `rate_limited`（带 `Retry-After`） |
| `ModelRouteNotFoundError` | 404 | `model_not_found` |
| `ModelScopeForbiddenError` | 403 | `forbidden` |
| `QuotaExceededError` | 429 | `quota_exceeded`（累计口径**不带** `Retry-After`：永远不会恢复，给了只会诱导重试） |
| `TenantError` / `OpenAPIError` | 自带 `status` / `code` | 同上 |
| 其他一切 | 500 | `internal_error`，body 固定「内部错误」（不泄露内部信息） |

响应体统一是 `{"error": {"code": "...", "message": "..."}}` —— `code` 在 `error` 下面，
不在顶层。客户端按 `error.code` 分支比只看状态码更稳：同样是 429，`rate_limited`
可以立刻重试，`quota_exceeded`（累计口径）重试无用。

### 4.2 方式一：用它（推荐）

第 3 步用的是 `HmacTokenVerifier` + `/auth/dev-token`，密钥写死、token 自己签 ——
那是**演示用**的。生产要换成你家的令牌体系，口子只有一个方法：

```python
from apexpilot.gateway.auth import AuthGateway, Claims, RateLimit

class MyVerifier:                      # 结构上满足 TokenVerifier，不需要继承
    def verify(self, token: str) -> Claims:
        payload = your_jwt_decode(token)          # ← 换成你的验签（RS256 / introspection 都行）
        return Claims(
            subject_id=payload["sub"],            # 必填
            tenant_id=payload.get("org_id"),      # 多租户才有
            scopes=frozenset(payload.get("scope", "").split()),
            expires_at=payload.get("exp"),
        )

gateway = AuthGateway(MyVerifier(), rate_limit=RateLimit(capacity=60, refill_per_second=1.0))
app = create_asgi_app(router=router, auth=gateway, public_paths=("/healthz",))
```

`public_paths` 里只放**不需要身份**的端点（健康检查、登录回调）。除此之外一律要凭证。

`verify` 必须返回的 `Claims`（与 `Principal` 字段名刻意一致，`AuthGateway` 里是纯拷贝）：

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `subject_id` | `str` | 必填 | 主体标识（JWT 的 `sub`） |
| `tenant_id` | `str \| None` | `None` | 多租户才有 |
| `scopes` | `frozenset[str]` | 空集 | 权限集合 |
| `expires_at` | `float \| None` | `None` | **`AuthGateway` 不会用它**。过期判定必须在 `verify` 里做（`jwt.decode` 默认会做） |
| `issued_at` | `float \| None` | `None` | 签发时间，同样不参与判定 |
| `raw` | `Mapping[str, Any]` | `{}` | 原始声明，留给你自查；**别当业务字段的传输信道** |

只有 `subject_id` 是必填（`Claims` 是 frozen dataclass，但没有非空校验 —— 空字符串也能构造出来，这一点靠你的 `verify` 把关）。

验证两条就够了：

```bash
curl -s -o /dev/null -w '%{http_code}\n' localhost:8000/usage                                # 401
curl -s -o /dev/null -w '%{http_code}\n' localhost:8000/usage -H "authorization: Bearer $T" # 200
```

三个坑（完整版含 RS256 + JWKS 示例，见 `扩展清单.md` §2.13）：

- `Claims` 的字段名与 `Principal` **刻意一致**（`subject_id` / `tenant_id` / `scopes`），
  别做字段名转换，也别往里塞业务字段；
- 匿名用 `authenticate_optional()`，它**照样过 IP 限流** —— 否则「不登录额度少」会变成「不登录无限」；
- 上游 Ingress / API 网关已验过签时，**别再装** `IdentityMiddleware`：两边都装等于验两次签、扣两次额度。

### 4.3 方式二：自己实现 HTTP 鉴权

已经有 FastAPI / Flask / Go 网关，或者想用自己的中间件 —— **认证那层完全不用**，
SDK 里只剩两样东西：

| 还要用 | 不用 |
|---|---|
| `Principal`（`kernel.policy` 里，四个字段的 dataclass） | `TokenVerifier` / `HmacTokenVerifier` / `sign_token` |
| `ModelGateway.provider_for(principal, route)`（要配额 / 记账时） | `AuthGateway` / `IdentityMiddleware` / `create_asgi_app(auth=)` |

`Principal` 的全部字段（就这四个，没有隐藏状态）：

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `subject_id` | `str` | 必填 | **构造时校验非空并自动 strip**，传空串会 `ValueError` —— 错误停在构造点，不留给下游猜 |
| `tenant_id` | `str \| None` | `None` | 多租户隔离用 |
| `scopes` | `frozenset[str]` | 空集 | 构造时自动转成 `frozenset`；用 `principal.has_scope("x")` 判（**区分大小写**） |
| `is_anonymous` | `bool` | `False` | 匿名标记。`require_scope()` 见它就**直接拒**，不让它流入规则判定 |

```python
# FastAPI：你自己的 Depends 就是 AuthGateway
from apexpilot.kernel.policy import Principal

@app.post("/chat")
async def chat(req: ChatRequest, user: User = Depends(get_current_user)):
    principal = Principal(
        subject_id=user.id,
        tenant_id=user.org_id,
        scopes=frozenset(user.scopes),        # ← 见下面提醒
    )
    agent = Agent(name="chat", instructions="...",
                  model=gateway.provider_for(principal, "smart"))
    return await agent.run([Message.user(req.text)])
```

⚠️ 权限要不要写进 `scopes`，取决于**路由配置**，不是一律要求：`ModelRoute.requires_scope`
有值时（如 `"model:invoke"` / `"model:premium"`），不匹配会抛 `ModelScopeForbiddenError`；
不配就是 `None`、不判。所以看到这个错，先看路由该不该要这个权限，再看 principal 带对了没。

**完全不接 HTTP（CLI / 定时任务 / worker）**：一行鉴权代码都不需要。要配额时 principal
就是「记账主体」，`subject_id` 写 `cron:daily-report` 这种即可：

```python
principal = Principal(subject_id="cron:daily-report", scopes=frozenset({"model:invoke"}))
agent = Agent(name="job", instructions="...", model=gateway.provider_for(principal, "cheap"))
```

判断标准：三条同时成立，`gateway.auth` 整个都不用 import —— ① 不靠 SDK 验签
② 不靠 SDK 限流 ③ 不接 `ModelGateway`（不需要配额 / 计费）。少一条就还要 `Principal`，
但 **`Principal` 在 `kernel.policy` 里，跟 `gateway.auth` 无关**。

为什么鉴权排在配模型之前：模型调用是**第一次真花钱**的动作，身份要在那之前定下来，
第一笔账才能记到人头上。

## 5 配置模型（接真实供应商）

### 5.1 先看内置的协议适配器（大多数情况到这就够了）

SDK 内置两个**协议**适配器，零第三方依赖。判断标准不是「哪家厂商」，而是「哪套协议」：

| 你的供应商 | 用哪个 | 认的协议 |
|---|---|---|
| DeepSeek / 通义 / 月之暗面 / 智谱 / MiniMax / 硅基流动 / vLLM / Ollama（`/v1`）/ one-api / LiteLLM / Together / Groq | `OpenAICompatibleProvider` | `POST {base_url}/chat/completions` + SSE |
| **Azure OpenAI** | 同上 + `headers={"api-key": ...}` | 同上（Azure 不收 Bearer，见下） |
| Anthropic / 兼容 Messages 的网关 | `AnthropicProvider` | `POST {base_url}/v1/messages` + 命名 SSE 事件 |
| Gemini / Bedrock / Vertex / 私有协议 | 自己实现（§5.2） | —— |

```python
import os

from apexpilot.providers import OpenAICompatibleProvider

provider = OpenAICompatibleProvider(
    api_key=os.environ["DEEPSEEK_API_KEY"],
    model="deepseek-chat",
    base_url="https://api.deepseek.com",   # 根地址，不要带 /chat/completions
    vendor="deepseek",                     # 只影响 model_id 与计量归属，不参与请求
)
# provider.model_id == "deepseek:deepseek-chat"

agent = Agent(name="assistant", instructions="...", model=provider)
```

两个类的参数：

| 参数 | 默认 | 说明 |
|---|---|---|
| `api_key` | 必填 | 空串直接 `ValueError`——装配期就拒，而不是等第一次请求吃 401 |
| `model` | 必填 | 原样发给端点的 `model` 字段 |
| `base_url` | OpenAI 类：`https://api.openai.com/v1`；Anthropic 类：`https://api.anthropic.com` | **根地址**，路径由适配器拼 |
| `vendor` | `openai-compat` / `anthropic` | **只影响 `model_id` 前缀与计量归属**，不参与请求 |
| `timeout` | `180` | 秒 |
| `headers` | `None` | 仅 OpenAI 类：追加并覆盖同名请求头 |
| `max_tokens` | 仅 Anthropic 类，`4096` | 这个协议**必填**；单次调用可传 `max_tokens=` 覆盖 |
| `transport` | `None` | 测试注入用：传了就不碰网络 |

**Azure 是唯一需要特殊处理的「兼容」厂商**：它用 `api-key` 头而不是 `Authorization: Bearer`，
两者同时出现会 401。适配器检测到 `api-key` 时会**主动去掉 Bearer**：

```python
provider = OpenAICompatibleProvider(
    api_key=os.environ["AZURE_OPENAI_KEY"],
    model="gpt-4o-mini",
    base_url="https://<resource>.openai.azure.com/openai/deployments/<deploy>",
    vendor="azure",
    headers={
        "api-key": os.environ["AZURE_OPENAI_KEY"],
        "api-version": "2024-06-01",
    },
)
```

想先确认装配对不对（**不发真实请求、不花钱**）：试验台的「OpenAI 兼容协议适配器」与
「Anthropic Messages 协议适配器」两个面板会报 `model_id`、能力声明和环境里有没有凭证。

两个协议各自的结构差异（`system` 位置、SSE 事件形状、`tool_result` 合并规则）见
[api/model.md](api/model.md) 与 `扩展清单.md` §2.1。

### 5.2 自己实现（协议不标准时才需要）

只有第三种协议才需要手写。`ModelProvider` 就两个属性和一个流式方法：

```python
from apexpilot.agentkit import BaseModelProvider, ModelCapabilities, ModelChunk
from apexpilot.agentkit.message import ToolCall


class MyProvider(BaseModelProvider):
    @property
    def model_id(self) -> str:
        return "my-vendor:my-model"

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities(supports_tools=True)

    async def _astream(self, messages, *, tools=(), **options):
        # 把 messages / tools 转成你供应商的请求体，把流式响应转成 ModelChunk
        async for delta in my_vendor_sdk.stream(...):
            if delta.text:
                yield ModelChunk(delta_text=delta.text)
            if delta.tool_call:
                yield ModelChunk(
                    delta_tool_calls=(ToolCall(
                        id=delta.id,
                        name=delta.name,
                        arguments=delta.arguments,
                    ),),
                    finish_reason="tool_calls",
                )
```

把 `EchoProvider` 换成它就完事，`Agent` 那一侧不用改。
`agentkit` 只认抽象，不认供应商 —— 这也是它不装任何第三方 SDK 的原因。

### 还要配额与计费：让 agent 走网关

上面解决的是「怎么问模型」。如果还要管「谁能问、能问多少、算谁的钱」，就把
agent 接到模型网关 —— **一行，不用动任何供应商代码**：

```python
from apexpilot.gateway.model import ModelGateway, ModelRoute
from apexpilot.kernel.policy import Principal

gateway = ModelGateway([ModelRoute("smart", MyProvider())])

# 嵌入场景（CLI / 定时任务 / 测试）：没有 HTTP 认证层，身份要自己造。
# HTTP 服务里不写这行 —— 直接用 request.principal，认证层已经填好了。
# scope 按路由的 requires_scope 来（上面这条路由没配，所以现在不判；见 §4.3）
principal = Principal(subject_id="alice", scopes=frozenset({"model:invoke"}))

# 每个请求现绑：principal 不同，配额与账目就不同
agent = Agent(
    name="demo",
    instructions="你是示例助手。",
    model=gateway.provider_for(principal, "smart"),
)
```

`provider_for` 只做一件事：把 `(principal, 路由名)` 绑成一个 `ModelProvider` 形状的
视图。此后 agent 每一轮模型调用都经过准入（路由 → scope → 配额）与结算（账本 +
计量），`result.usage` 与账本记的是同一份；对外报的是路由名，供应商叫什么不会被
调用方看到。

⚠️ **别在启动时绑一次就复用** —— 那等于把所有用户都记到同一个身份上，配额形同虚设。
每请求建一个 `Agent` 即可，它只是 dataclass 加元组整理，很轻。

**`principal` 从哪来**：`Principal` 是普通 dataclass，SDK 全局没有「当前用户」这种
东西，所以来源分两路 ——

| 场景 | 怎么拿 |
|---|---|
| HTTP 请求 | 用 `request.principal`。`create_asgi_app(auth=...)` 或中间件链的 `IdentityMiddleware` 会从 Bearer token 验签后自动填好（两者选一，都装就是验两次签、扣两次限流额度） |
| CLI / 定时任务 / 测试 / worker | 自己造：`Principal(subject_id="alice", scopes=frozenset({"model:invoke"}))` |

匿名身份不会「默认放行」：`authenticate_optional()` 会显式返回
`Principal(..., is_anonymous=True)`，而 `require_scope` 对匿名直接拒绝。

接入自家认证的完整写法见 §4（口子只有 `TokenVerifier.verify(token) -> Claims`，
RS256 + JWKS 示例在 `扩展清单.md` §2.13）。

缺 scope 或超配额抛的是 `ModelScopeForbiddenError` / `QuotaExceededError`（不是
`ModelError`），所以不会被 ReAct 当成「工具失败」自我纠正着继续烧额度。

三种写法对照（档 2 / 档 1 / 档 0）见 `sdk/examples/providers/gateway_provider.py`，
完整契约见 [model.provider](api/model.md#modelprovider)。

## 6 加一个自己的工具

（这一节故意还用 `EchoProvider`：调工具时不该被供应商网络问题干扰，工具能不能调通
应该是一个独立变量。）

打开 `app.py`，加一个函数：

```python
@tool(id="module:demo.word_count")
def word_count(text: str) -> dict[str, Any]:
    """数一下文本里有多少个词。"""
    return {"count": len(text.split())}
```

工具 id 必须是 `<命名空间>.<名称>` 形状（`module:demo.word_count`），
命名空间标来源：内置用 `builtin.`、模块用 `module:`、MCP 用 `mcp:`。
写错形状会在登记时被拒，不会静默生效。

⚠️ 装饰之后 `word_count` **不再是普通函数**，而是一个 `ToolSpec`。
按需要选：

| 想做的事 | 写法 |
|---|---|
| 在业务代码里直接调用 | `word_count.fn("a b c")` |
| 按 schema 校验后调用（模型走的就是这条） | `await word_count.ainvoke({"text": "a b c"})` |
| 看看给模型的工具描述长什么样 | `word_count.schema()` |

参数类型不对时 `ainvoke` 不会抛异常，而是返回 `ok=False` 和错误信息 ——
模型给的参数不可信，这一层必须挡住，不能让错误值跑到业务函数里。

然后把它两处都加上：

```python
register_tools(app.ctx.tool_registry, [echo, word_count])
agent = Agent(
    name="demo",
    instructions="你是示例助手，需要信息时调用工具。",
    model=EchoProvider(),
    tools=(echo, word_count),   # 这里
    limits=AgentLimits(max_steps=4),
)
```

再跑一次 `python app.py` —— 你的工具已经进链路了。

工具这条线还有两个方向：用**别人写好的**工具见 §11（MCP 客户端），工具该**在哪跑**
（时长/内存/进程隔离）见 §14（沙箱）。

## 7 把 agent 暴露成一个 HTTP 端点

前面几节都在「脚本里跑」。这一节把它变成能被外部调用的服务 —— 也是 §4 的鉴权和
§5 的模型第一次合到同一条链上。

```python
# app.py
import os

from apexpilot.adapters.http import Response, Router, create_asgi_app
from apexpilot.agentkit import Agent
from apexpilot.agentkit.message import Message
from apexpilot.gateway.auth import AuthGateway, HmacTokenVerifier
from apexpilot.gateway.model import ModelGateway, ModelRoute
from apexpilot.providers import OpenAICompatibleProvider

provider = OpenAICompatibleProvider(
    api_key=os.environ["DEEPSEEK_API_KEY"],
    model="deepseek-chat",
    base_url="https://api.deepseek.com",
    vendor="deepseek",
)
models = ModelGateway([ModelRoute("smart", provider)])

router = Router()


async def chat(request):
    body = request.json() or {}
    text = str(body.get("message") or "").strip()
    if not text:
        return Response.error(400, "bad_request", "message 不能为空")

    # 每请求新建 Agent：principal 不同，账就记在不同人头上
    agent = Agent(
        name="chat",
        instructions="用一句话回答用户。",
        model=models.provider_for(request.principal, "smart"),
    )
    result = await agent.run([Message.user(text)])
    return Response.json({"reply": result.message.text, "steps": result.steps})


router.post("/chat", chat)      # 注意：不是装饰器

app = create_asgi_app(
    router=router,
    auth=AuthGateway(HmacTokenVerifier(os.environ["APEX_SECRET"])),
    public_paths=("/healthz",),
)
```

起服务（`app` 是标准 ASGI callable，server 由你选）：

```bash
uvicorn app:app --port 8000

curl -s localhost:8000/chat -H "authorization: Bearer $T" \
  -H 'content-type: application/json' -d '{"message":"你好"}'
# => {"reply":"...","steps":1}
```

四条会踩的：

- **`router.post` 不是装饰器**。它是 `post(path, handler)` 两参数方法，写成
  `@router.post("/chat")` 会直接 `TypeError`。要装饰器风格得自己包一层。
- **handler 必须返回 `Response`**。返回 dict 会 `TypeError` —— 这是刻意的，猜着序列化
  一次，就是给调用方一个形状不对的 JSON。
- **每次请求新建 `Agent`**。`provider_for` 刻意不缓存（缓存键是 principal，主体数量
  没有上界）；复用 Agent 等于把所有用户记到同一个身份上，配额形同虚设。
- **`request.principal` 不会是 None**（除 `public_paths` 里的路径）。认证在路由之前，
  handler 里判空反而说明你把端点加进白名单了。

`request` 上能拿到：`request.json()`（body）、`request.params`（路径参数）、
`request.query`、`request.principal`、`request.app_state`（`create_asgi_app(state=...)`
传进来的对象）。同步 handler 也支持，但模型调用是 IO，用 `async def`。

## 8 长对话怎么办

§7 那个端点是无状态的：每次请求都从一句 `Message.user(text)` 开始。真跑几轮就会撞两堵墙：

- **超窗口** —— 硬失败，模型直接报错；
- **早期约束被挤掉** —— 不报错，只是模型开始不遵守开头说的规则。

SDK 按「近 → 远」给了三层，各有各的适用范围：

| 层 | 解决什么 | 用什么 | 谁来触发 |
|---|---|---|---|
| 窗口策略 | 超窗口 | `Agent(memory=MemoryPolicy(...))` | **Agent 内部自动** |
| 检索注入 | 早期信息被挤掉 | `recall_relevant(...)` | 你要手动插 |
| 长期记忆 | 跨会话（用户偏好、事实） | `MemoryService.put/recall` | 你要手动读写 |

### 8.1 窗口策略：压缩 + 截断（配了就自动生效）

```python
from apexpilot.agentkit import Agent, MemoryPolicy

agent = Agent(
    name="chat",
    instructions="...",
    model=provider,
    memory=MemoryPolicy(
        max_history_messages=40,    # 硬截断：最后防线；None 表示不截
        summarize=True,             # 压缩：把超窗口的早期对话压成摘要
        summarize_threshold=20,     # 超过 20 条才压
        summarize_keep_recent=6,    # 最近 6 条保留原文
        summarize_timeout=20.0,     # 摘要调用超时就降级为截断，不阻塞对话
    ),
)
```

不用自己调 `compress_history`——`Agent.run` 内部的顺序是**先压缩、再截断**：压缩减少损失，
截断保证不超窗口。

四条要知道的：

- **`summarize` 默认 `False`**。每压一次多一次模型调用，这是成本决策，所以不默认开。
- **只截断不压缩的代价是不报错**，只表现为「模型突然不遵守一开始的约束」。这类问题很难
  归因——要么开压缩，要么别把关键约束只放在第一句。
- 构造期就校验（`summarize_keep_recent < summarize_threshold`、`threshold >= 2`），
  写错了装配就失败，不会等到线上。
- 摘要有指纹缓存（`_summary_cache` 挂在 Agent 上）：同一段被压掉的内容不会每轮重复花调用。

### 8.2 检索式注入：把被挤掉的关键句按需捞回来

压缩是有损的。某几句被压掉了、而当前这轮正好需要，用 `recall_relevant`：

```python
from apexpilot.agentkit import recall_relevant

result = recall_relevant(
    history, query=user_text,
    top_k=3, min_score=0.2, max_chars=600, keep_recent=6,
)
if result.message is not None:
    history = (*history[:1], result.message, *history[1:])   # 摘要之后、最近消息之前
```

它**不改** `history`，只返回一条可直接插入的 Message——插哪由你决定。两个默认值是有意的：
放不下的片段**整条跳过**而不是截断（半句话比没有更误导），最近 `keep_recent` 条不参与检索
（已在窗口里，避免重复）。默认打分是字符 bigram 覆盖率、零依赖；语义检索传
`scorer=` 接你自己的 embedding。

### 8.3 长期记忆：跨会话的那些

会话历史是「这次聊了什么」，长期记忆是「这个人是谁」。这里有两个子问题：**记在哪**、**怎么用**。

#### 8.3.1 四种 scope，没有「智能体」

```python
from apexpilot.adapters.memory import InMemoryStore
from apexpilot.kernel import MemoryScope
from apexpilot.modules.memory import MemoryService

memory = MemoryService(InMemoryStore())      # 生产换 SqlMemoryStore 或自己的 MemoryStore
scope = MemoryScope(type="user", id="alice")
```

`type` 只有四个合法值：

| type | id 是什么 | 典型用途 |
|---|---|---|
| `app` | app_id | 应用级共享：全局配置、跨用户成立的事实 |
| `tenant` | tenant_id | 组织 / 租户级偏好 |
| `user` | user_id | 个人偏好、个人信息 |
| `thread` | thread_id | 本次会话的临时记忆 |

**没有 `agent`**。写 `MemoryScope("agent", ...)` 直接抛 `MemoryInvalidError`：

```
memory_invalid: 未知的 scope 类型 'agent'，合法值：app, tenant, user, thread
```

这是设计选择而非遗漏：scope 表达的是**数据归属**（这条记忆属于谁），而 agent 是**读取者**——
同一个 agent 服务所有用户，它的「经验」本质上是应用级资产。要让记忆按智能体隔离，
不改框架的三种做法：

```python
MemoryScope("app", app_id), kind=f"agent:{agent_name}"    # ① 应用级 + kind 约定（推荐）
MemoryScope("thread", f"agent:{agent_name}")              # ② id 里带 agent 名
kind="agent_profile", key=f"{agent_name}:tone"            # ③ key 前缀隔离
```

主键是 `(scope.type, scope.id, kind, key)`。**用 `MemoryScope` 而不是裸 tenant_id**，
否则各模块各写一套分域，最后对不上。

#### 8.3.2 两种使用方式：给工具，还是自己注入

| 方式 | 怎么写 | 优点 | 代价 |
|---|---|---|---|
| **A 给 Agent 工具** | `make_tools(memory)` 生成 `module:memory.remember` / `.recall` | 模型自己判断记不记、查不查；成本只在需要时发生；每次写入有 trace | 依赖模型自觉 |
| **B 宿主注入** | 调用前 `recall` 拼进 messages | 确定性：每轮都注入 | 每轮一次召回 |

A 的关键是**不做自动抽取**：自动抽取每轮多一次 LLM 调用，而且错误静默——直到几天后 Agent
很自信地说出过时结论才发现，还没法审计。做成工具后，「记不记」由模型在对话里自己判断。

```python
from apexpilot.modules.memory import make_tools

agent = Agent(name="chat", instructions="...", model=provider,
              tools=(*make_tools(memory),))
```

B 的写法——**拼进 `instructions`**，不是插system 消息：

```python
import json

hits = await memory.recall(user_text, MemoryScope("user", user_id), top_k=3)

base = "你是一个耐心的助手。"
if hits:
    # 用 json.dumps 而不是直接 f"{h.entry.value}"：后者是 Python repr（单引号），
    # 模型对合法 JSON 的解析稳得多
    facts = "\n".join(
        f"- {h.entry.key}: {json.dumps(h.entry.value, ensure_ascii=False)}" for h in hits
    )
    instructions = f"{base}\n\n关于当前用户的已知事实：\n{facts}"
else:
    instructions = base

# 每请求新建 Agent（§7 就是这么做的），所以 instructions 可以带当前用户的事实
agent = Agent(name="chat", instructions=instructions,
              model=models.provider_for(request.principal, "smart"))
result = await agent.run([Message.user(user_text)])
```

**不要 `history.insert(0, Message.system(...))`** —— `Agent` 的 `instructions` 是唯一的
系统提示，传进来的 messages 里再带一条 `role=system` 会直接 `AgentInputError`
（两条 system 会让不同模型的优先级表现不一致，所以宁可报错）。

**零嵌入时召回是字面包含，不是语义**：

```
query='用户偏好中文'     -> [('lang', 1.0)]    ← 整句是条目 text 的子串
query='中文'           -> [('lang', 1.0)]
query='用户喜欢什么语言'   -> []               ← 语义近义，查不到
query='lang'           -> []                  ← key 不参与匹配
```

要语义检索必须同时注入 `embeddings=` 与 `vectors=`（构造期强制两者同给或同省，只给一个直接报错）。
字面匹配是**合法的降级**——本地小工具够用，但别期待它做语义召回。

另外三条：

- 并发保护传 `expected_version=`（乐观锁），冲突抛 `StaleMemoryError`；
- `put` 先写正文再写向量：反过来会产生「向量命中但正文查不到」的孤儿；
- `value` 是结构化真相，`text` 只喂嵌入模型——所以想被语义召回，就**把话说成句子写进 `text`**。

### 8.4 会话历史存哪

上面三层都假设「你手里有一份 history」。跨请求保存它用 `ChatService`：

```python
chat.append(scope, conversation_id, Message.user(text))     # 只追加
page = chat.page(scope, conversation_id, limit=50)           # seq 游标翻页
```

只追加 + seq 游标翻页 + tenant/owner 隔离；不做编辑、不做 SSE 编码、不做跨会话检索。
不想用它就自己存——`history` 只是一个 `Sequence[Message]`。

**默认实现是内存的，进程一停就没了。** 要留住历史就换 SQLite——同一个 `ChatStore`
协议，`ChatService` 一行都不用改：

```python
from apexpilot.adapters.sqlite import SqliteChatStore
from apexpilot.modules.chat import ChatService

store = SqliteChatStore("/var/lib/app/chat.db")   # 目录必须可写
chat = ChatService(store)
```

A2A 任务同理换 `SqliteTaskStore`（客户端可能隔很久才回来查）。两者都只追加不改写，
`seq` 重启后接着涨。**多副本部署时 SQLite 只是单机方案**——两个副本写同一个文件会锁冲突。
完整取舍（scope 隔离、同 id REPLACE 语义、怎么自己写一个 PostgreSQL 版）见
[tutorial 17.4 把内存换成 SQLite](tutorial/17-launch.md)。

### 8.5 三层怎么分工

| 信息 | 放哪 | 为什么 |
|---|---|---|
| 这次对话说了什么 | 会话历史（ChatService 或你自己的表） | 要顺序、要完整 |
| 早期关键信息 | 窗口策略（压缩）+ 检索注入 | 省 token，按需捞 |
| 用户是谁、偏好、长期事实 | 长期记忆（MemoryService） | 跨会话，与本次对话无关 |

最常见的错是**把长期记忆当会话历史用**：从记忆里召回几条拼成 context，结果顺序乱了、
user/assistant 的角色边界也没了。记忆是「事实」，历史是「对话」，两者别混。

还有一类信息不在这三层里：**你自己文档库里的事实**。它不来自这次对话，也不属于
「用户是谁」，而且往往比对话窗口大几个数量级——那属于 §12 知识库。

## 9 开发一个插件

### 9.1 生成骨架

```bash
apex plugin new user_profile
```

```
user_profile/
├── __init__.py           # 只做导出：MANIFEST / TOOLS / register
├── manifest.py           # 模块自描述：id / version / abi / 依赖 / 暴露面
├── plugin.py             # 装配入口：登记 manifest + 注册工具
├── tests/test_plugin.py  # 三条契约测试（脚手架已生成）
├── README.md
└── .gitignore
```

插件名同时是 **Python 包名**与**模块 id**，只允许小写字母开头、由小写字母/数字/下划线组成。
名字不合法会被直接拒——它后面要参与工具命名空间与模块依赖解析。

### 9.2 三个文件各写什么

`manifest.py` —— 登记与 ABI 判定都读它（`version` 随便涨，`abi` 只在宿主接口变更时改）：

```python
from apexpilot.kernel import ModuleManifest

MANIFEST = ModuleManifest(
    id="user_profile",
    version="0.1.0",
    abi="1.1",
    description="user_profile 插件",
    enabled_by_default=False,
)
```

`plugin.py` —— 装配入口，两件事：登记 manifest（依赖解析要用）、注册工具：

```python
from typing import Any

from apexpilot.agentkit import register_tools, tool
from apexpilot.kernel import App

from .manifest import MANIFEST


@tool(id=f"module:{MANIFEST.id}.echo")
def echo(text: str) -> dict[str, Any]:
    """原样回显输入。"""
    return {"echo": text}


TOOLS = (echo,)


def register(app: App) -> None:
    app.ctx.modules.register(MANIFEST)
    register_tools(app.ctx.tool_registry, TOOLS)
```

`__init__.py` —— 只导出，契约按这三个名字验收：

```python
from .manifest import MANIFEST
from .plugin import TOOLS, register

__all__ = ("MANIFEST", "TOOLS", "register")
```

### 9.3 加一个工具

```python
@tool(id=f"module:{MANIFEST.id}.lookup", description="按用户 id 查资料，需要用户信息时调用")
def lookup(user_id: str, *, verbose: bool = False) -> dict[str, Any]:
    """查用户资料。"""
    return {"user_id": user_id, "verbose": verbose}


TOOLS = (echo, lookup)      # 别忘了加进 TOOLS：加载器按它预检与校验
```

三条规则：

- **id 前缀必须是 `module:<MANIFEST.id>.`**。加载器会拒掉别的命名空间——防冒充：
  没这条，插件能注册 `module:knowledge.search` 这类别人的工具。
- **`description` 是给模型看的**，写「什么时候该调用它」，不是「它内部怎么实现」。
  模型靠这句话决定要不要调，写成实现说明等于没写。
- **参数的类型注解就是 schema**。模型按它填参数；`ainvoke` 会按它校验，
  类型不对返回 `ok=False` 而不是抛异常（模型给的参数不可信，这层必须挡住）。

### 9.4 开发循环

```bash
pytest user_profile/tests -q      # 三条：契约全绿 / happy path / 坏参数被拦住
apex contract ./user_profile      # 十二项契约检查，全绿才算合规
```

十二项分别查：

| 检查 | 查什么 |
|---|---|
| 包可导入 | 包名与目录对得上、没有 import 期异常 |
| 模块清单 / 模块标识 | `MANIFEST` 是 `ModuleManifest` 且 id 与包名一致 |
| ABI 兼容 | `abi` 与宿主兼容（不是「相等」，兼容规则看 `kernel/abi.py`） |
| 装配入口 / 装配成功 | `register` 可调用，且在**干净 app** 上装配不抛异常 |
| 登记模块 | 装配后 manifest 真的进了 `ctx.modules` |
| 启动期校验 | `startup()` 通过（含 ABI 与覆盖声明校验） |
| 注册工具 / 工具命名 / 工具描述 | 工具都进表、前缀属于自己、描述合法 |
| README | 有 `README.md` |

有失败项时退出码是 1，可以直接挂进 CI。**0 失败 0 警告**才算合规——脚手架生成的就是全绿的，
改出警告多半是漏了 README 或把工具 id 写到了别的命名空间。

## 10 装配插件

开发完只是「能装」。装配方式有两种，差别在于**失败时会不会留下半成品**。

### 10.1 两种方式

**直接调（起步够用）**：

```python
from user_profile import register

app = create_app(Settings(app_name="host", env="dev"))
register(app)      # 先装配
app.startup()      # 再启动：这一步会校验插件声明的 abi
```

**用 `PluginLoader`（生产建议）**：

```python
from apexpilot.kernel import PluginLoader

loader = PluginLoader(app)          # 只需要 app.ctx
report = loader.load("user_profile")

if not report.ok:
    print(report.stage, report.reason)
    print("怎么修：", report.remedy)     # 直接给修复建议，不用回去查文档
else:
    print(report.module_id, report.tools, f"{report.duration_ms}ms")
    # report.tools 是扁平化后的注册名：module:user_profile.echo → module_user_profile__echo
```

为什么值得多这两行：`register(app)` 是插件作者写的代码，中途抛异常会留下**注册了一半**
的注册表——它不报错，只是行为诡异，比启动失败难查得多。加载器先预检、再按快照回滚：

```
ok=False stage=register  reason="register() 抛错：RuntimeError: 装配到一半炸了"
→ 模块残留: False   工具残留: 否
```

### 10.2 九步预检

`load()` 内部按顺序做九件事，`report.stage` 就是「卡在哪」：

| stage | 做什么 / 卡在这说明什么 |
|---|---|
| `import` | 导入包。失败多为没装、名字拼错、缺第三方依赖 |
| `contract` | 查 `MANIFEST` / `TOOLS` / `register` 三件套齐全、`TOOLS` 是 tuple/list |
| `manifest` | `MANIFEST` 必须是 `ModuleManifest` 真类型（**不接受 duck typing 冒充**） |
| `abi` | `check_compat` 判定兼容（只判定不改状态，时序上就是要在这时判） |
| `duplicate` | module id 已登记则拒（**同名拒绝，不覆写**） |
| `namespace` | 每个工具 id 必须是 `module:<自己的 id>` 前缀，防冒充 |
| `dependency` | `requires` 里的模块 id 必须都已登记。卡在这说明依赖没装或 id 写错，例如 `缺少依赖模块：module_that_does_not_exist` |
| `register` | 快照 → 调 `register(app)` → 抛错则回滚 |
| `verify` | **装完验收**：manifest 真进了 `ctx.modules`？`TOOLS` 里每个工具真进了 registry？少一个都回滚 |

最后一步值得单说：加载器**不信任 `register` 的执行结果**。插件可能写完 `MANIFEST` 却忘了
`ctx.modules.register(MANIFEST)`，或者 `TOOLS` 里列了三个只注册了两个——这两种情况下
`register` 不报错，但模块依赖解析和 MCP 暴露都会出错。所以装完要验，验不过就回滚。

失败**不抛异常**（否则批量装时一个坏插件会让调用方整批放弃），结论全在 `PluginReport` 里：

```python
loader.load_all(["a", "b", "c"])     # 坏的返回 ok=False，不影响其余

# 插件要发布给别人装：在插件自己的 pyproject.toml 声明，装上即被发现
# [project.entry-points."apexpilot.plugins"]
# user_profile = "user_profile"
loader.load_entry_points()           # group 默认 "apexpilot.plugins"
```

### 10.3 注册之后怎么用

| 插件提供 | 落到哪 | 怎么用 |
|---|---|---|
| 工具（`TOOLS`） | `app.ctx.tool_registry` | `Agent(tools=(...))` 引用，或按 id 取 |
| 模块（`MANIFEST`） | `app.ctx.modules` | `ctx.modules.all_manifests()` 里可见 |
| 其它 | 插件 `register` 里自己往 ctx 上挂 | 事件订阅、策略等 |

三条边界，都是设计决定不是遗漏：

- **不自动扫描目录**。装配期代码持有 `AppContext` 全权，发现来源必须显式声明——所以
  没有「把插件丢进某个目录就生效」这回事。
- **不做热卸载**。卸干净需要「谁在用」的登记表，没有就必须不做。
- **插件不负责 HTTP 暴露**。`register(app)` 拿到的是 `app`，`app.ctx` 里没有 router；
  要挂路由得宿主把 router 传进闭包（见 §7）。

### 10.4 「模块」是什么

一句话：**插件是可加载的代码包，模块是它在宿主侧的登记身份**。

| `ModuleManifest` 字段 | 作用 |
|---|---|
| `id` / `version` / `abi` | 唯一标识、实现版本、与宿主的接口契约 |
| `requires` / `provides` | 依赖与被依赖的能力 id，**存字符串不存模块对象** |
| `overrides` | 覆盖哪些已有模块（启动期校验） |
| `nodes` | 声明式节点 |
| `enabled_by_default` | 默认是否启用（脚手架给的是 `False`） |
| `mcp` | 对 MCP 客户端的暴露白名单（见 §10.5） |
| `description` | 自描述 |

`requires` 为什么存字符串：存对象会让「启用清单」变成「已 import 清单」，那就失去了
关闭可选模块的能力。`ctx.modules.resolve(enabled)` 按启用清单解出依赖顺序——模块参与
**启动编排**，工具只是执行单元。

`ctx.modules` 的接口：`register` / `get` / `all_manifests` / `snapshot` / `restore` / `resolve`。

### 10.5 想让插件对外变成 MCP

在 manifest 里声明暴露面：

```python
from apexpilot.kernel import McpExposure, ModuleManifest

MANIFEST = ModuleManifest(
    id="user_profile",
    version="0.1.0",
    abi="1.1",
    mcp=McpExposure(tools=("lookup",)),    # 短名，不带 module: 前缀
)
```

- `tools` 存**工具短名**：完整 id 在 server 装配时才拼。存完整 id 的话，同一个模块换个
  前缀就全错，而「前缀」本来是 registry 的职责。
- 默认 `MANIFEST.mcp = None` 即**不暴露**。理由是可回收性不对称：漏列一个工具只需加一行，
  漏排一个敏感工具是**不可回收**的数据事故——客户端可能已经调过了。
- 之后由宿主用 `gateway/mcp` 的 `mount_streamable` / `mount_sse` / `serve_stdio` 挂成
  MCP server（见 [api/index.md](api/index.md) 的 MCP 一节）。

反过来——**消费别人 MCP server 的工具**：SDK 内置了客户端（`agentkit/mcp`），三种传输
（stdio / Streamable HTTP / 旧版 HTTP+SSE）都能连，远端工具直接变成 `ToolSpec` 交给 Agent。
见下一节。

## 11 接别人写好的工具（MCP 客户端）

§6 的工具是你自己写的。这一节是**别人已经写好的**：MCP server（filesystem、Postgres、
内部运维平台……）连上去就能用，不用重写一遍。

### 11.1 三种传输，怎么选

| 传输 | 对端长什么样 | 什么时候用 |
|---|---|---|
| `StdioTransport` | 你给一条命令，客户端起子进程 | 本地工具、CLI 形态的 server（最常见）|
| `StreamableHttpTransport` | 单个 HTTP 端点，一个 URL | 远程 server；新规范，优先选 |
| `LegacySseTransport` | `GET /sse` 建长连接 + `POST /messages` 投递 | 老 server 只认旧规范时 |

三者的**协议核心是同一份**：握手、请求按 `id` 关联、`tools/list` 自动翻页、`tools/call`
结果提取、超时与断链。只有「消息怎么进出」不同，所以换传输不用改调用代码。

### 11.2 最小可用：stdio 接 filesystem

```python
import asyncio

from apexpilot.agentkit import Agent, AgentLimits
from apexpilot.agentkit.mcp import MCPClient, StdioTransport, mcp_tools
from apexpilot.agentkit.message import Message


async def main() -> None:
    transport = StdioTransport(
        ["npx", "-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
    )
    async with MCPClient(transport, name="fs") as client:
        print(client.server_info["name"], client.protocol_version)  # 握手结果

        tools = await mcp_tools(client, only=["read_file", "list_directory"])
        print([spec.id for spec in tools])  # ['mcp:fs.read_file', ...]

        agent = Agent(
            name="fs-agent",
            instructions="用文件工具回答问题。",
            model=provider,          # §5 的任意 provider；要配额就传 provider_for(...)
            tools=tools,
            limits=AgentLimits(max_steps=6),
        )
        print((await agent.run([Message.user("看下 /tmp 有什么")])).message.text)


asyncio.run(main())
```

**工具 id 是 `mcp:<server>.<tool>`** —— `name=` 就是那个命名空间。它同时是权限边界：
两个 server 有同名工具也不会撞车，日志里也能看出调用打到谁身上。

`only=` 是白名单。不传就全要 —— 但**默认应该传**：远端 server 可能暴露几十个工具，
全塞给模型会让工具选择变差，也会把不该给的写操作递到模型手上。

`mcp_tools` **只取一次工具清单**（工具快照）。别每轮都调：工具集在运行期基本不变，
每轮重取会让「模型看到的工具」随会话漂移，属于最难查的那类问题。真要换工具就重连，
并接受一次显式的抖动。

### 11.3 远程 server：Streamable HTTP

```python
from apexpilot.agentkit.mcp import MCPClient, StreamableHttpTransport

transport = StreamableHttpTransport(
    "https://mcp.internal.example.com/mcp",
    headers={"authorization": f"Bearer {token}"},   # 鉴权头由你给
)
async with MCPClient(transport, name="ops", timeout=15.0) as client:
    print(await client.call_tool("query_metrics", {"q": "error_rate"}))
```

两件容易自己写错的事，客户端已经替你做了：

- **响应体按 `content-type` 分派**：server 可以一次回 JSON，也可以回一串 SSE 事件，两种都认；
- **`Mcp-Session-Id` 会话头**：它只出现在 `initialize` 的响应里，之后每个请求自动带上。

老 server 只认旧规范就把传输换成 `LegacySseTransport("https://old.example.com/sse")`，
其余代码不变。旧规范有个形态陷阱：POST 只负责投递（回 202 空体），真正的结果从那条
`GET` 长连接回来 —— 这一点也已经在传输层处理了。

### 11.4 四类失败，分别怎么办

| 异常 | 什么情况 | 该做什么 |
|---|---|---|
| `MCPConnectionError` | 子进程起不来 / 连不上 / 流断了 | 查命令、网络、对端是否活着；可以重试 |
| `MCPTimeoutError` | 握手或调用超时 | 调大 `timeout=`，或查对端是不是慢 |
| `MCPProtocolError` | JSON-RPC 层面不成立（方法不存在、没声明 tools 能力） | **别重试**，改调用方式 |
| `MCPToolError` | 调用成立、工具业务失败（`isError=true`） | **别重试**，看错误信息改参数 |

后两类必须分开：把 API 限流包成 `MCPProtocolError`，客户端会当成协议 bug 去改代码；
包成 `MCPToolError`，它才知道「这次业务失败，重发也没用」。

### 11.5 客户端不做什么

- 不做 `resources` / `prompts` / `roots`：只做工具，其余等真实需求；
- 不处理 server → client 的请求（sampling / elicitation）：那要客户端有回调通道；
- 不做 OAuth 授权流程：`headers=` 给你，token 怎么换发是宿主的事；
- **不重试**：重试归上层。客户端自己重试会把一次失败在账本上变成多次消耗。

想先在面板上点一下：`cd workbench && npm run dev` → 试验台选「MCP 客户端（stdio 真跑）」。
那条探针是**真跑**的——后端起一个内联 stdio server 走完握手与一次 `tools/call`，返回的
`output` 是对端真产出的，不是写死的字符串。

## 12 知识库（让模型读你的文档）

§8 的三层都是在「本次对话」里做文章。知识库解决的是另一回事：**你的文档根本没进过对话**，
但回答问题需要它。

### 12.1 一个知识库 = 三个注入

```python
from apexpilot.adapters.embedding import HashingEmbedding
from apexpilot.adapters.vector import MemoryVectorStore
from apexpilot.modules.knowledge import Document, KnowledgeBase, MemoryChunkStore

kb = KnowledgeBase(
    embeddings=HashingEmbedding(dim=256),   # 怎么把文字变成向量
    vectors=MemoryVectorStore(),            # 向量存哪、怎么相似度搜
    chunks=MemoryChunkStore(),              # 块原文存哪
)
```

三个都是注入的，`KnowledgeBase` 自己不持有任何连接，同进程可以有多个实例互不干扰。
上面这三个是**零依赖可跑**的实现，用来跑通流程；生产上把 `HashingEmbedding` 换成
真嵌入（会走网络）、把两个 Store 换成数据库实现即可，上层代码不变。

### 12.2 入库与检索

```python
import asyncio


async def main() -> None:
    result = await kb.ingest(
        Document(
            doc_id="gateway-guide",
            title="模型网关指南",
            text="## 配额\n配额按 token 计数，窗口与累计两档同时生效。\n\n## 路由\n路由表把名字映射到 provider。",
        )
    )
    print(result.doc_id, result.chunks, result.dimension)   # gateway-guide 2 256

    for hit in await kb.search("配额怎么算", top_k=3):
        print(round(hit.score, 3), hit.chunk.chunk_id, hit.chunk.meta.get("heading"))
        print(hit.chunk.text)


asyncio.run(main())
```

`ingest` 的两个参数值得调：`max_chars=800` / `overlap=100` 是默认值。**切分是检索质量的
第一道杠杆**——被从句子中间劈开的片段，嵌入再准也不像原意。所以先换两三次参数看块边界，
再决定用什么。

`SearchHit` 带三个分数（`score` / `vector_score` / `rerank_score`），不是冗余：只给最终分的
话，「是向量就没找着，还是重排把它压下去了」这类问题无从诊断。

### 12.3 检索到的东西怎么用

两种接法，别混：

**① 当上下文注入**（你控得住格式，适合「标准问答」）

```python
hits = await kb.search(question, top_k=3)
context = "\n\n".join(hit.chunk.text for hit in hits)
prompt = f"仅根据下列资料回答，资料里没有就说不知道。\n\n资料：\n{context}\n\n问题：{question}"
```

**② 当工具给模型**（模型自己决定搜不搜、搜几次，适合「探索型」）

```python
@tool(id="module:kb.search")
async def search_docs(query: str) -> dict[str, Any]:
    """在内部文档库里检索。"""
    hits = await kb.search(query, top_k=3)
    return {"hits": [{"text": h.chunk.text, "source": h.chunk.chunk_id} for h in hits]}

agent = Agent(..., tools=(search_docs,))
```

工具方式记得把 `source`（`chunk_id`）一起返回——回答不带出处的话，用户没法核对。

### 12.4 这一层不管什么

- **不做 PDF / Word / HTML 解析**：只收 `str`。解析属于宿主，也属于你自己的业务判断
  （表格、扫描件、正文抽取质量差别很大）；
- **不做块级增量更新**：切分策略一换块 id 就变，稳定的增量需要一个不会变的分块标识，
  本版没做。同一 `doc_id` 重入是**整体替换**；
- **不做多路召回融合**（BM25 + 向量并查）：需要索引与打分归一化；
- **不做查询改写**：那要模型，且会掩盖检索本身的问题；
- **不返回兜底内容**：没命中就是空列表。宁可空，不可给不相关的——后者会让模型自信地胡说。

## 13 会话

这个词在 SDK 里指**两件完全不同的事**，先分清：

| 你说的「会话」 | 是哪个 | 在哪 |
|---|---|---|
| 这轮对话说了什么（历史） | `ChatService`：只追加 + seq 游标翻页 | 已在 **§8.4** 讲过 |
| 借一个运行时句柄（连接/进程/临时目录） | `PooledSessionProvider`：并发上限 + 等待超时 + 空闲回收 | 本节 |

搞混的后果很具体：你需要的是「别把数据库连接打爆」，却去存对话历史，问题一点没解决。

### 13.1 为什么需要池

一个「会话」是一条有状态的资源：数据库连接、SSH 连接、浏览器上下文、临时目录。
它们的共同点是**开一个很贵、且天然有上限**。不池化就是每次请求新建一个，
高峰期直接把对端打满。

```python
from apexpilot.adapters.session import PooledSessionProvider, SessionPoolError

pool = PooledSessionProvider(
    factory=lambda: connect_to_some_backend(),   # 怎么开一个
    max_size=2,                                  # 同时最多几个
    acquire_timeout=0.2,                         # 等多久算超时
)

try:
    with pool.session() as handle:               # 借；退出 with 自动还
        handle.do_something()
except SessionPoolError as exc:
    ...                                          # 等不到名额
```

`max_size` 被真的压满时，第 3 个调用会**等** `acquire_timeout` 然后抛 `SessionPoolError`，
不是静默排队到天荒地老。这一点值得在压测里亲自看一眼：串行点击永远看不到上限，
一次只借一条，池永远不会满。

### 13.2 最容易踩的一个坑：它是同步阻塞的

等待名额用的是 `Condition.wait`，**同步**。放进 async 协程会直接卡住事件循环
（默认卡 0.2s，`acquire_timeout` 调大就卡多久）：

```python
# ✗ 错误：直接 with，把事件循环卡死（卡多久取决于 acquire_timeout）
with pool.session() as handle:
    handle.do_something()

# ✗ 也错误：只调 __enter__ 不配对 __exit__，名额永久泄漏，池很快就不再出货
handle = await asyncio.to_thread(pool.session().__enter__)


# ✓ 正确：「借-用-还」整体包成一个同步函数，再丢给线程池
def _work(arg: str) -> str:
    with pool.session() as handle:      # 进出都在同一个线程里
        return handle.do_something(arg)


result = await asyncio.to_thread(_work, "payload")
```

为什么不能拆开借和还：`池` 靠 `__exit__` 才能把名额吐回去。借到后忘了还，`max_size` 会
在一次业务异常后永久少一格，而且**不报错**——只是之后越来越容易超时。

### 13.3 池不管什么

- **不做健康检查**：借出去的句柄坏了，池不知道；用 `closer` 或自己判活；
- **不做跨进程协调**：池是进程内的。多 worker 部署时，`max_size` 会**每个进程各算一份**，
  总连接数 = `max_size × worker 数`——这是部署时最常见的一笔误账；
- **不保证先到先得**：`Condition.notify` 不承诺公平。等太久就调大上限，别指望排队顺序；
- **不放回坏句柄**：异常路径上句柄会被丢弃而不是还回池里。听起来好，但意味着
  一次批量故障后池会“缩水”——需要 `factory` 能持续补货。

## 14 沙箱（管住工具在哪跑）

先说一个最容易误解的点：**沙箱包的不是「随便跑一段代码」，而是「工具在哪跑」**。
它的输入是 `ToolSpec` + 参数，不是一段脚本。

### 14.1 接上就是一个参数

```python
from apexpilot.agentkit.sandbox import SandboxRegistry

registry = SandboxRegistry()          # 内置 inprocess / subprocess
agent = Agent(
    name="demo",
    instructions="...",
    model=provider,
    tools=(my_tool,),
    sandbox=registry.resolve("subprocess"),   # 这一行
)
```

不传 `sandbox=` 就是旧行为（直接 `spec.ainvoke`）。**默认不开是故意的**：假装默认有隔离
比没有隔离更危险，而且旧版语义也不该被静默改掉。

沙箱包住的是**所有**工具调用，一个不漏。它管「在哪跑、限额多少」，**不管参数对不对**
——参数校验只在 `spec.ainvoke` 里做一次。两边都校验，迟早出现两套结论不一致。

### 14.2 「你想要」与「实际强制」是两回事

```python
from apexpilot.agentkit.sandbox import Limits

limits = Limits(
    wall_seconds=5.0,        # 最多跑 5 秒
    cpu_seconds=2.0,         # CPU 时间
    memory_bytes=256 << 20,  # 内存上限（不是每个实现都支持）
    max_output_bytes=64 * 1024,   # 默认就有：64KB
)
# 传进 execute；或者构造沙箱时给默认值
```

关键在 `memory_bytes` 这种字段：**它可能被静默忽略**。所以每个实现都必须如实报告
自己真强制了什么：

```python
caps = registry.resolve("subprocess").capabilities()
print(caps.summary())        # process: cpu,wall,output,file,proc
for note in caps.notes:
    print("  ", note)        # 例：本平台不支持内存上限；不做网络隔离
```

`notes` 里写的是**为什么没做到**（darwin 上 `RLIMIT_AS` 设不上、子进程做不到
`network=none` 等）。只看「配了沙箱 = 安全」，赌输的那次表现是「以为隔离了网络，实际没有」，
而且不可回收。

### 14.3 两种失败要分开

| 现象 | 是什么 | 怎么办 |
|---|---|---|
| `ToolResult(ok=False)` | 工具跑了但失败了 | 回填给模型，它通常能换参数重试 |
| `SandboxError` | **这次调用根本没法开始**（不可跨进程、限额配错） | 改配置或换实现 |

`Agent` 内部把两者都回填给模型（不让整条链崩）,但语义不同：前者是业务问题，后者是配置问题。

### 14.4 换成自己的实现

实现 `name` / `capabilities()` / `execute()` 三个成员就能注册：

```python
registry.register(DockerSandbox(image="python:3.11-slim"))
```

`register` 覆盖同名实现必须显式 `override=True`。静默覆写会让「谁最终生效」不可推断，
而且被覆盖的往往是**隔离更强**的那个——方向恰好反了。

### 14.5 沙箱不管什么

- **不做策略选择**：「什么时候用 inprocess、什么时候用 container」是宿主的策略，
  SDK 只给名字表；
- **不内置 Docker / microVM**：两者都要求外部守护进程与镜像，做进 SDK 就把
  「零依赖可嵌入」变成假的；
- **不做跨实现性能对比**：那不是能力，是基准测试。

## 15 观测、审计、结构化输出、缓存

这四件都在 SDK 里，但**默认全关**：不设钩子、不装 sink、不开缓存。这样嵌入式形态不会被静默拖重。

### 15.1 把指标接出去

SDK 只做「标准名 + 标准形状」的聚合，exporter 由你接（Prometheus / OTel 都不进核心包）：

```python
from apexpilot.kernel import MetricsRegistry
from apexpilot.kernel.metrics import LLM_TOKENS

metrics = MetricsRegistry()
metrics.set_hook(lambda sample: print(sample.as_dict()))   # 你的 exporter 写在这里

metrics.counter(LLM_TOKENS, 128, route="smart", kind="in")
with metrics.timer("api_latency", route="/chat", status="200"):
    pass
```

- 不调 `set_hook` = **完全关闭**（热路径只判断一次 `hook is None`）。
- 钩子必须非阻塞；它抛异常只累加 `metrics.dropped`，不会影响业务。
- 标准名清单在 `apexpilot.kernel.metrics.METRIC_NAMES`，**新增指标要先登记再用**。

### 15.2 审计事件（契约进 SDK，存储留你）

```python
from apexpilot.kernel import Actor, AuditTrail, LoggingAuditSink, ResourceRef

trail = AuditTrail(LoggingAuditSink())          # 默认只写日志；落库自己实现 AuditSink
trail.emit(
    "authz.denied",                              # 十个必发触发点见 REQUIRED_ACTIONS
    actor=Actor("user-1", "tenant-a"),
    resource=ResourceRef("tool", "builtin.echo"),
    outcome="deny",
    reason_code="insufficient_capability",
)
```

- `extra` 里的 `token` / `password` / `authorization` 一类键会被**丢弃**（不是打码）；
  需要引用凭证就传 `credential_id`。
- sink 抛异常只累加 `audit.dropped`，业务照常成功。

### 15.3 结构化输出

```python
from apexpilot.agentkit import ResponseFormat, StructuredRunner

SCHEMA = {
    "type": "object",
    "required": ["title", "score"],
    "properties": {"title": {"type": "string"}, "score": {"type": "number"}},
}

runner = StructuredRunner(provider, ResponseFormat(schema=SCHEMA))
result = await runner.ainvoke(messages)
result.value        # 已通过 schema 校验
result.via          # json_schema / json_object / none（走过哪条降级链）
```

- 供应商声明了 `structured_output="json_schema"` 就走原生强约束；否则自动降级到
  JSON 模式 + 本地校验，再不行就提示词兜底 + 有限次修复。
- 校验失败抛 `StructuredOutputError`（带原始文本与错误路径），**绝不返回半成品**。
- 与流式互斥：同时开会抛 `StructuredRequiresNonStreamError`。

### 15.4 模型响应缓存

```python
from apexpilot.agentkit import CachePolicy, CachingProvider

cached = CachingProvider(provider, policy=CachePolicy(enabled=True, ttl=300))
```

- 默认 `enabled=False`，包一层不改变任何行为。
- **永不缓存**：带 `tools` 的调用、`temperature > 0.2`、含图片/音频的消息。
- 流式命中按原块边界回放，每块带 `cache_hit=True`；`cached.stats` 有命中率与跳过原因。
- 缓存键包含 messages / 采样参数 / 工具 schema / response_format，任一变化即 miss。

### 15.5 多副本：把内存实现换成 Redis

```python
from apexpilot.adapters.redis_store import (
    RedisBucketStore,
    RedisIdempotencyStore,
    RedisNamespace,
    connect,
)

redis = connect("redis://localhost:6379/0")      # 需要 pip install 'apexpilot-framework[redis]'
ns = RedisNamespace("my-app")                    # 键按 app 隔离，一进程多实例互不串

bucket = RedisBucketStore(redis, namespace=ns)    # 限流令牌桶（多副本安全）
idem = RedisIdempotencyStore(redis, namespace=ns) # 跨进程幂等：claim() / release()
```

- 令牌桶的时间取 **Redis 服务端的 TIME**，副本时钟漂移不影响额度。
- 跨进程幂等用 `claim(key, ttl=...)` / `release(key)`；`lock_for()` 在 Redis 实现上**故意抛错**
  —— 返回一个进程内锁等于给你一个假锁。
- Redis 连不上就抛 `RedisUnavailableError`，**不会**悄悄退回内存实现。

---

## 16 把韧性打开（重试 / 降级 / 熔断）

供应商超时和 5xx 是必然而非意外。三件事都挂在**网关**上（不是 provider 上），
所以每接一家供应商不用重写一遍重试；而且**默认全关**——不写策略就与没有这层完全一致。

```python
from apexpilot.gateway.model import BreakerPolicy, ModelGateway, ModelRoute, RetryPolicy

gateway = ModelGateway(
    [
        ModelRoute(
            "smart",
            openai_provider,
            retry=RetryPolicy(max_attempts=2, base_delay=0.5),   # 首发 + 2 次重试
            fallbacks=("safe",),                                 # 重试耗尽才降级
            breaker=BreakerPolicy(failure_threshold=5, open_seconds=30),
        ),
        ModelRoute("safe", local_provider),                      # 不配策略 = 老行为
    ]
)
```

三条边界，都是踩过才知道的：

| 场景 | 行为 | 为什么 |
|---|---|---|
| 流式**已吐出 chunk** 后失败 | 抛 `stream_interrupted`，**不重试** | 重来一次会让前端拼出两段不连续的文本，比报错更难查 |
| 降级到备用路由 | 重新做配额预检 | 降级不能绕开配额，否则配额形同虚设 |
| 计量 | 只记最终那一次 | 重试 3 次记 3 次用量 = 账单翻倍 |

- 只重试四类：`timeout` / `connection` / `rate_limited` / `server_error`。
  参数写错、内容被过滤、上下文超长**永不重试**——重试一万次也是同样的结果。
- 熔断键是 `provider.model_id`，**不做全局熔断**：一个模型挂不牵连其他模型。
- **多副本必须换共享熔断**，否则每个副本各熔一段，整体失效时间变成 N × `open_seconds`：

  ```python
  from apexpilot.adapters.redis_store import RedisBreakerStore

  gateway = ModelGateway(
      routes,
      breaker_store=RedisBreakerStore(
          redis, namespace=ns, failure_threshold=5, open_seconds=30
      ),
  )
  ```

  半开期的探测位用 Redis `SET NX` 抢，**只放一个副本进去探**；抢不到的直接快速失败。
- 想点着看：`npm run dev` → 模型 → 「韧性（重试/降级/熔断）」，三步连着跑：
  只坏 1 次 → 重试成功；一直坏 → 降级；再调 → 熔断直接跳过 provider。

---

## 17 细粒度权限（RBAC / ABAC）

`scope` 只能表达「一类操作」，表达不了「这条记录归谁」。权限分两层，**都要过**：

```
gateway/auth  scope        「你能不能进这扇门」
kernel/rbac   capability   「进门后能动哪张桌子」
```

```python
from apexpilot.kernel import (
    Action,
    MemoryPolicyStore,
    MemoryRoleStore,
    RbacEngine,
    RbacPolicy,
    Role,
)

roles = MemoryRoleStore()
roles.add_role(Role("viewer", frozenset({"doc:read"})))
roles.add_role(Role("editor", frozenset({"doc:write"}), inherits="viewer"))   # 单链继承
roles.assign("alice", "acme", "editor")

policies = MemoryPolicyStore()
policies.add(RbacPolicy("own-docs", capability="doc:write", owner_only=True))     # 只能改自己的

rbac = RbacEngine(roles, policies)
decision = rbac.check(principal, Action("doc", "write", {"owner": "bob"}))
print(decision.effect)        # Effect.DENY
print(decision.reason_code)   # policy_denied —— 有 capability，但策略不许
```

四条边界（每条都对应一类真实事故）：

| 场景 | 行为 | 为什么 |
|---|---|---|
| 缺 capability | 403 `insufficient_capability`，理由里**只有 capability** | 带上资源 id，403 就成了存在性探测接口 |
| 角色源 / 策略源挂了 | 503 `policy_unavailable` | 与「没权限」分开，否则一次存储故障会被当成用户权限不足 |
| 角色继承成环 | 装配期 `ValueError` | 运行期才发现的表现是死循环或能力静默丢失 |
| 策略写了几条 allow | **白名单**：不命中就拒 | 否则「只写几条 allow」会变成「其余全放行」，与写的人本意相反 |

- 角色的 capability 用 `resource:action`，支持 `doc:*` 与 `*`，**不做前缀通配**（`doc*`
  会连 `doc_secret` 一起放行，而写配置的人看不出差别）。
- 策略只支持五个条件：capability / tenant / `owner_only` / `context_equals` / `require_scopes`。
  要更复杂的判断就在宿主里写代码——**不做通用 DSL**，因为 DSL 一旦能算表达式就得有人维护解释器。
- 想点着看：`npm run dev` → 内核 → 「细粒度权限」，四步连跑（读→写→删→自我提权）。

---

## 18 事件：SSE 与 WS 两条传输

同一份事件流可以挂两种出口，**规则只有一套**：

```python
from apexpilot.adapters.http import WebSocketApp, WebSocketAuth, WebSocketRouter
from apexpilot.gateway.event import EventGateway, mount_events, mount_events_ws

events = EventGateway(bus, allowed_topics=("domain.", "telemetry."))

mount_events(router, events)                       # SSE：GET /events（Last-Event-ID 续推）
ws_router = WebSocketRouter()
mount_events_ws(ws_router, events)                 # WS： GET /events/ws
websocket = WebSocketAuth(WebSocketApp(ws_router), auth)   # 浏览器 WS 不能带 Authorization 头
```

| 维度 | SSE | WS |
|---|---|---|
| 续推游标 | `Last-Event-ID` 头 | 首帧 `{"resume_from": 12}` 或 query `resume_from=12` |
| 序号 | `id: 13` | `{"seq": 13, ...}` —— **同一个数字** |
| 能不能补课 | 响应头 `x-event-replay: offset\|none` | **首帧 hello**（WS 没有响应头） |
| 背压 | `domain` 至少一次 / `telemetry` 最多一次 | 同一套，不另立 |

三点必须知道的：

- **凭证只能走 query**：浏览器的 `new WebSocket()` 不能设置 `Authorization` 头，
  所以用 `?token=<jwt>`。`WebSocketAuth` 就是干这件事的，不包它 principal 恒为 None。
- **拒绝握手用 1008**（policy violation）：缺 scope、topic 不在白名单、首帧超时。
  客户端看到 1008 该去改请求，**不要重连重试**——重连只会一直 1008。
- **`replay: none` 就别假装能续推**：没有 store 时 seq 为 `null`，断了只能从新事件开始。

想点着看：`npm run dev` → 事件 → 「事件 WS 推送（补课 + 续推）」，面板会
发布 → 连上补课 → 再发布 → 从上一 seq 续推，证明不重不丢。

---

## 19 记忆自动抽取

手动「记住这个」没人会用；但自动写数据又有风险——写重或写错，用户画像就慢慢失真。
两条硬要求因此不是加分项：**幂等** 与 **冲突可追溯**。

```python
from apexpilot.adapters.memory import InMemoryStore
from apexpilot.modules.memory import ExtractionPolicy, MemoryExtractor, MemoryService

memory = MemoryService(InMemoryStore())
extractor = MemoryExtractor(
    memory,
    model,                                       # 任意 ModelProvider（走 Q-20 结构化输出）
    policy=ExtractionPolicy(every_turns=6, token_threshold=1500),
)

# 生产路径：每轮顺手喂一句，**不 await** —— 达阈值才排后台任务
extractor.observe(scope, "我在上海，用 UTC+8")

# 想立刻抽（脚本 / 测试 / 面板）
result = await extractor.flush(scope, ["我在上海", "项目用 pytest -q"])
print(extractor.stats())      # dropped 是最该盯的数
```

四条边界：

| 场景 | 行为 | 为什么 |
|---|---|---|
| 同一句话抽两次 | 不新增、**版本号不动** | 抬版本会让乐观锁白失败一次，而内容其实没变 |
| 改口（同 key 新值） | 覆盖，旧值进 `meta["superseded"]` 链 | 记忆的价值一半在"现在是什么"，另一半在"曾经是什么" |
| 模型挂了 | `ok=False` + `dropped+=1`，**不抛给对话** | 记忆模块挂了不能让人聊不下去 |
| 形状不对 | 整批丢弃（不是猜） | 猜出来的记忆比没有记忆更坏 |

- `observe()` 是同步方法：调用方只能"顺手喂一句"，不能 `await` 它。
- 后台同一时刻只跑一个抽取任务——对话越快，排队只会让抽取越多。
- 想点着看：`npm run dev` → 记忆 → 「记忆自动抽取」，四步连跑：
  抽 → 再抽（版本不变）→ 改口（superseded 链）→ 模型挂掉（HTTP 仍 200）。

---

## 20 文档解析（PDF / Word / HTML）

`KnowledgeBase.ingest()` 只吃纯文本。用户的文档是 PDF——中间那一步不能靠宿主
「自己想办法」，因为 **溯源信息全在这一步产生**，丢了就找不回来。

```python
from apexpilot.modules.knowledge import default_registry

parsed = default_registry().parse(pdf_bytes, filename="手册.pdf")

print(parsed.parser, parsed.meta["pages"])          # pdf 12
print(parsed.blocks[0].locator)                     # {'page': 1}

# 直接喂给知识库；locator 按段落序号进 meta["locators"]
await kb.ingest(parsed.as_document("manual", "手册"))
```

| 格式 | 实现 | locator | 依赖 |
|---|---|---|---|
| `.txt` / `.md` / `.markdown` | 标准库 | 行号 + 当前标题 | 无 |
| `.html` / `.htm` | 标准库 `html.parser` | 标题路径 + 段落序号（跳脚本/导航） | 无 |
| `.pdf` | `pypdf` | 页号（1 起） | `apexpilot[parsers]` |
| `.docx` | `python-docx` | 段落序号 + Heading 样式 | `apexpilot[parsers]` |

三条不妥协：

1. **没装 extras 就报错，不返回空文本。** `parser_unavailable` vs `unsupported_format`
   必须分得开——前者是环境问题，后者是输入问题。返回空会让用户去查文件，查不到。
2. **每个块都要有 locator。** 检索结果只说"在某篇文档里"，等于没有溯源。
3. **`text` 由 blocks 拼出，不用原始解码结果。** 这是解析层与切分层之间唯一的公共
   坐标（`chunk.meta["paragraph"]` ↔ `meta["locators"]` 下标）。

自己的格式（扫描件 OCR、Excel、Confluence 导出）：

```python
registry = default_registry()

@dataclass(frozen=True)
class OcrParser:
    name = "ocr"
    extensions = (".png", ".jpg")

    def parse(self, data, *, filename=""):
        return ParsedDocument.from_blocks(
            [ParsedBlock(text=ocr(data), locator={"page": 1})], parser=self.name
        )

registry.register(OcrParser())     # 扩展名被占用会拒绝注册（不静默覆盖）
```

---

## 21 上下文预算与组装

`compress_history` 让历史变短，但它不知道"还能装多少"。组装器回答的是另一个问题：
**这一次调用里，谁进、谁不进、为什么。**

```python
from apexpilot.agentkit import ContextAssembler, ContextBudget, Layer, Priority

assembler = ContextAssembler(
    ContextBudget(max_tokens=8000, reserve_output=2000),   # 留 2000 给输出
    tool_rank=lambda tool: recent_calls[tool["name"]],     # 有调用频率就传进来
)

ctx = assembler.build([
    Layer("system", Priority.P0, messages=(system_message,)),
    Layer("user", Priority.P0, messages=(Message.user(question),)),
    Layer("tools", Priority.P1, tools=tuple(tool_schemas)),
    Layer("memory:profile", Priority.P2, messages=(recalled,), score=0.9),
    Layer("knowledge:doc-1", Priority.P2, messages=(chunk,), score=0.4),
    Layer("history", Priority.P3, messages=already_compressed_history),
])

print(ctx.explain())
# 108/600 tok，4 条消息，2 个工具
#   system[P0] kept 14tok
#   user[P0] kept 14tok
#   tools[P1] kept 23tok
#   memory:profile[P2] kept 10tok
#   knowledge:doc-1[P2] dropped 204tok  (整条丢弃（不做半句裁剪）)
#   history[P3] trimmed 47tok  (丢掉最旧 9 条)
```

| 段 | 优先级 | 超预算时 | 为什么这样 |
|---|---|---|---|
| system / 当前输入 | P0 | **报错**（`context_overflow`） | 丢了就不是同一个问题了；这是配置错，不该在运行时悄悄降级 |
| 工具 schema | P1 | 按 rank 裁数量，**保留原序** | SDK 不知道调用频率，宿主传 `tool_rank`；重排会偷偷改掉模型对工具偏好的推断 |
| 记忆 / 知识召回 | P2 | **整条丢**，分低的先丢 | 半句上下文比没有更糟 |
| 历史对话 | P3 | 从最旧开始丢，且**不留孤儿 tool 消息** | 没有配对 `tool_call` 的工具结果，多数供应商直接 400 |

三处容易踩的：

1. **`reserve_output` 不是装饰。** 把输入塞到刚好满额，输出会被截断在半句话上——比报错更难查，因为看起来"答完了"。
2. **`build()` 是同步纯函数。** 压缩在调用之前做完，组装器不碰网络；同样输入必得同样输出，所以能缓存、能断言（两次组装的 JSON 字节级一致）。
3. **输出顺序按输入顺序，不按优先级。** 优先级只决定"谁先被丢"。按优先级拼出来的是 system/工具/记忆/历史乱序，模型读不懂。

模板库只到"取 + 渲染"，版本与 A/B 留宿主：

```python
from apexpilot.agentkit import DictTemplateSource, PromptLibrary

library = PromptLibrary(DictTemplateSource({"persona": "你是 {role}，回答简洁。"}))
system = library.system("persona", role="审稿人")

# 缺 id → template_not_found；源挂了 → template_source_unavailable
# 两者分开：前者改 id，后者重试或告警。空模板绝不返回。
```

- 想点着看：`npm run dev` → 上下文 → 「上下文组装」，三步连跑：
  宽松预算（一条不丢）→ 收紧到 220（只丢 P2/P3）→ 压到 P0 以下（400 `context_overflow`）。

---

## 22 跨 Agent 与 MCP 扩展面

### 22.1 A2A 客户端：把别的 Agent 当成任务服务

```python
from apexpilot.gateway.a2a import A2AClient, InProcessTransport

client = A2AClient(InProcessTransport(other_agent_server), name="b-agent")

task = await client.send("帮我查一下发布顺序")
task = await client.get(task.id)        # 轮询
task = await client.cancel(task.id)     # 取消（仅非终态）

# 六态一起消费：input-required 不是错误，是协议的一部分
task = await client.run("帮我查一下发布顺序", on_input_required=lambda t: ask_user(t))
```

| 状态 | 客户端该做什么 | 做错了会怎样 |
|---|---|---|
| `completed` / `failed` / `canceled` | 返回 | —— |
| `input-required` | 调 `on_input_required` 拿补充信息，带 `task_id` 续发 | 当失败处理 → 正常的"确认一下"场景崩掉 |
| `submitted` / `working` | 等一轮再 `tasks/get` | 直接返回 → 拿到一个还没结果的任务 |

三类错误分得开（重试策略完全不同）：`A2ARemoteError`（对方明确拒绝，`rpc_code` 保留原始码）、`A2ATransportError`（连不上，可重试）、`A2AMethodUnsupportedError`（-32601，该换方法）。

`stream()` 的诚实说明：服务端只实现了三个同步方法，**传输不支持真 SSE 时降级为轮询**——降级写在文档里，不是偷偷换语义。宿主接真流时给 transport 加 `stream()` 即可。

### 22.2 MCP：resources / prompts / sampling

```python
from apexpilot.agentkit.mcp import MCPClient, StdioTransport, SamplingResult

async def sampler(request):
    return SamplingResult(text=await my_model(request.prompt), model="my-llm")

client = MCPClient(StdioTransport(["node", "server.js"]), name="fs", sampler=sampler)

async with client:
    tools = await client.list_tools()                 # 自动翻页，结果快照住
    client.refresh()                                  # 需要新工具时显式重取

    await client.list_resources()                     # 能力未声明 → 本地先拒
    await client.read_resource("file:///docs/a.md")
    await client.list_prompts()
    await client.get_prompt("release-check", {"env": "prod"})   # 渲染在服务端做
```

四个要点：

1. **翻页遇到游标回环直接报错**。服务端一直回同一个 `nextCursor` 时，最糟的挂法不是报错，是不报错、不停、烧额度。
2. **工具要快照**。运行期每轮重取会让"模型看到的工具集"随会话漂移；服务端发 `notifications/tools/list_changed` 时快照自动失效。
3. **能力没声明就本地拒**（`resources` / `prompts`）。否则"服务端回了空列表"会被误读成"它没有资源"。
4. **sampling 是反向请求**（server → client）。不提供 `sampler` 就不在握手时声明该能力，收到请求回 `-32601`——沉默会让对端一直等到超时。

---

## 23 执行取消

`interrupt` 是**停下来等人**（审批、补信息），`cancel` 是**停下来不留**（用户点了取消、
超时、熔断）。两者混在一起，恢复逻辑就会去"恢复"一个本不该继续的任务。

```python
from apexpilot.agentkit.engine import (
    Engine, MemoryRunControlStore, RunState, check_cancelled,
)

control = MemoryRunControlStore()          # 多副本换成 Redis / 关系库实现
engine = Engine(graph, nodes, routers, control=control, audit_sink=sink)

# 别处（另一个进程也行）登记取消
control.request_cancel("run-42", reason="用户点了取消", requested_by="alice")

result = engine.run(run_id="run-42")
print(result.status, result.cancel.reason)   # cancelled 用户点了取消
```

节点内要更及时地停，就在干净的批次之间调一次：

```python
def long_node(cfg, state):
    for batch in batches:
        check_cancelled()        # 已取消 → 抛 RunCancelled，节点不产出
        do_work(batch)
    return {"done": True}
```

三处协作点，缺一处就会"点了取消还在跑"：

| 协作点 | 时机 | 为什么需要 |
|---|---|---|
| 节点边界 | 每个节点开始前 | 最便宜，覆盖绝大多数情况 |
| 节点内 `check_cancelled()` | 节点自己选的位置 | 长节点不主动看，就只能等它跑完 |
| 结束前 | 最后一个节点之后 | 期间的取消不能被"结果已产出"吞掉 |

四个不妥协：

1. **查 store，不查快照。** 上下文里放的是查询函数而不是取消请求——节点开始之后到达的
   取消也看得见。代价是每次 check 一次 store 读，所以调用点选在**批次之间**。
2. **不产生半个节点。** 取消返回的是**最后一次落盘**的检查点（通常是当前节点的
   `node_start` 快照）：恢复时重跑这个节点，已完成的节点一个都不重跑。
3. **强杀不做。** Python 线程无法被安全中断；强杀会留下半个节点的副作用，比晚一点停难收拾。
4. **审计失败不阻断取消。** 一个审计表写不进去，不该让"用户点取消"失败——日志告警即可。

`deadline` 复用同一机制：到点后在**下一个节点边界**转成取消（`requested_by="deadline"`），
不打断正在跑的节点。

- 想点着看：`npm run dev` → 直接打 `/run/cancel-demo`（`where=inside` / `before`），
  返回里同时有 `status` / `run_state` / `audit` / `events` 四份证据。

---

## 24 沙箱：能不能用，与防住了什么

沙箱有两个问题要分开回答，混在一起就会赌输：

- **能不能用**（环境事实）：这台机器上有没有 docker 守护进程、有没有 microVM runner；
- **防住了什么**（设计事实）：这个实现强制了哪些限额、隔离了哪些面。

```python
from apexpilot.agentkit.sandbox import SandboxRegistry

registry = SandboxRegistry()
probe = await registry.probe("docker")

print(probe.available, probe.code, probe.detail)
# False  sandbox_unavailable  找不到可执行文件 'docker'。容器/microVM 后端需要宿主机装好…
print(probe.capabilities.summary())
# container: cpu,wall,mem,output,file,proc,net,fs
```

`probe()` **不抛异常**：没注册、没装后端、守护进程没起，都收敛成
`available=False` + `code="sandbox_unavailable"` + 一句能直接给人看的原因，并且**照样
给出能力矩阵**——运维要能看出"缺的是环境，不是这个后端不支持"。探测本身失败，是
探测这个动作的设计错误。

### Docker 的固定基线

`--cap-drop ALL`、`--security-opt no-new-privileges`、`--network none`、`--read-only`、
`--rm` 是**基线**，故意不提供关闭参数——能被人一键关掉的基线等于没有基线。想加东西走
`extra_args`（比如 `--gpus`），但顶不掉基线。

限额与参数一一对应，可以逐项断言（少一条不会报错，只是隔离没了）：

| `Enforced` 字段 | 命令行参数 |
|---|---|
| `memory_bytes` | `--memory 256mb` |
| `cpu_seconds` | `--ulimit cpu=5`（累计 CPU 时间，不是 `--cpus` 核数） |
| `max_processes` | `--pids-limit 32` |
| `max_file_bytes` | `--ulimit fsize=…` |
| `network_isolated` | `--network none` |
| `filesystem_isolated` | `--read-only` |

### microVM 的诚实性

SDK **不实现虚拟化**：Firecracker / Kata / Cloud Hypervisor 的启动与设备直通是平台工程。
所以 `MicroVMSandbox` 只定义 runner 协议（stdin 进 JSON、stdout 出 JSON），能力矩阵里
只报 SDK 真能强制的两项（墙钟超时、输出上限），其余必须由使用方 `assume=` 显式声明，
且 `notes` 会写明"由宿主保证"。

**不声明就是 `False`。** 报满等于骗人，而隔离强度是会被当作安全前提依赖的。

- 想点着看：`GET /sandbox?candidates=docker,microvm` —— 候选后端**探测但不注册**，
  面板上能看到"docker 不可用 + 原因"，同时内置两项照常可用。

---

## 25 下一步

| 想知道 | 去哪 |
|---|---|
| 有哪些能力、现在什么状态 | [API 参考总索引](api/index.md) |
| 每个功能的输入/输出/错误码 | 同上，按模块点进去 |
| 想点着验证一下 | `cd workbench && npm run dev` → http://localhost:5174 |
| 改完代码怎么验 | `./scripts/ci.sh`（ruff → pytest → wheel → 洁净环境冒烟） |
| 插件合不合规 | `apex contract <插件目录>`，全绿才算合格 |
| 插件 ABI 与发版规则 | [T08 构建与版本策略](../../docs/实施/P1-T08-构建与版本策略.md) |
| MCP 客户端三类错误码 | [api/mcp.md](api/mcp.md) → 「MCP 客户端」一节 |
| 知识库 / 会话 / 沙箱的完整签名 | [api/knowledge.md](api/knowledge.md)、[api/session.md](api/session.md)、[api/sandbox.md](api/sandbox.md) |
| 把运行过程实时推给前端 | [tutorial 13.3 事件流](tutorial/13-surfaces.md)（`EventBus` + `EventGateway`，支持断线补课） |
| 接飞书 / 企微 / 邮件这类平台 | [tutorial 13.6 连接器](tutorial/13-surfaces.md)（入站去重 + 出站熔断） |

## 常见卡点

**`apex: command not found`** —— 用的是系统 python 而不是装了包的 venv。
用 `./.venv/bin/apex`，或先 `source .venv/bin/activate`。

**`doctor` 报「安装形态」是 warn** —— 正常，说明在跑仓库源码（editable）。
`pip install` 之后会变成 ok。

**`doctor` 报「kernel 零依赖」失败** —— 有人在 `apexpilot/kernel/*.py` 的模块顶层
import 了第三方包。可选依赖要在函数体内惰性导入（`kernel/app.py` 里的 fastapi 就是这么做的）。

**工具调用没触发** —— 假模型是按脚本走的；换成真实供应商后，确认
`ModelCapabilities(supports_tools=True)` 已声明，且工具的 `parameters` schema 能被模型接受
（`echo.schema()` 可以打印出来看）。

**`create_asgi_app(auth=...)` 和中间件链的 `IdentityMiddleware` 都装了** ——
一次请求会验两次签、扣两次限流额度。两者选一个：用了 `create_asgi_app` 就别在
中间件链里再装 Identity（`demo_server` 就是这么做的，原因写在它建链那行的注释里）。

**配额不生效，但调用看起来完全正常** —— Agent 拿到的是裸 provider
（`model=MyProvider()`），没经过网关。此时 scope、配额、记账全部静默失效，返回值
一模一样，只有账本不会涨。要治理就用 `gateway.provider_for(principal, 路由名)`。

**`principal` 从哪来** —— HTTP 请求里用 `request.principal`（认证层已填好）；
CLI / 定时任务 / 测试里没有认证层，必须自己
`Principal(subject_id="alice", scopes=frozenset({"model:invoke"}))`。SDK 里没有
「当前用户」这种全局状态，详见 §5 末尾那张表。
