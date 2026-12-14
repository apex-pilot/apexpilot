# demo_server

把 `gateway/auth` + `adapters/http` + `kernel/metering` 装起来的最小可跑应用。

**它唯一的用途**：让功能试验台的面板能「真实调用（非 mock）」——实施方案 §7.2
要求四件套里这一项必须真实，而 mock 是被明令禁止的。

**它不是生产样板。** 特别是 `/auth/dev-token`：那把签发权直接挂在公网上。

---

## 跑起来

不装第三方依赖（自带标准库 ASGI 宿）：

```bash
cd sdk
.venv/bin/python -m demo_server
# → ASGI demo 监听 http://127.0.0.1:8000
```

或者挂到 uvicorn（生产做法）：

```bash
uvicorn demo_server.app:app --reload
```

`port` 用 `APEX_DEMO_PORT` 覆盖。

---

## 五个端点

| 方法 | 路径 | 认证 | 用途 |
|---|---|---|---|
| GET | `/healthz` | 公开 | 存活检查 |
| POST | `/auth/dev-token` | **公开** | 签发开发令牌 |
| GET | `/auth/whoami` | Bearer | 回显身份与 scope |
| POST | `/echo` | Bearer + `chat` scope | 演示 403 |
| GET | `/usage` | Bearer | 回显计量汇总 |

以上五个是「入门五件套」，用来把认证与中间件跑通。**这之后 demo 已经长到 60+ 个端点**——它们是给 `sdk/workbench` 面板逐个真跑 SDK 用的，完整清单以 `app.py` 末尾的 `router.*` 注册为准（那是唯一真相，手写一份在这里必然漂移）。

其中 6 个专为「库内 API 也得上面板」而加（它们没有 gateway 路由，只是把 SDK 实现真跑一遍）：

| 方法 | 路径 | 面板 | 真跑什么 |
|---|---|---|---|
| POST | `/sandbox/egress` | `sandbox.egress` | 策略判定 + 空策略 fail-closed 探针 |
| POST | `/knowledge/embedding` | `knowledge.embedding` | 两两余弦 + 语义实现的两条构造期校验 |
| POST | `/knowledge/hybrid` | `knowledge.hybrid` | BM25 路 + 余弦路 + `rrf_fuse` |
| POST | `/memory/ttl` | `memory.ttl` | 写入 → 过期不可见 → `purge_expired` |
| POST | `/agent/trace-sink` | `agentkit.trace-sink` | 两节点图 → `TracingSink` 配出 span 树 |
| POST | `/mcp/oauth` | `mcp.oauth` | PKCE 授权 URL → 换令牌 → 自动刷新 |

`/mcp/oauth` 有一处如实标注的顶替：token 端点的 HTTP 一跳用注入的 `transport` 回了假响应（面板不可能要求你先去授权服务器注册客户端），其余都是真逻辑，响应里的 `note` 写明这一点。

---

## 手工走一遍

```bash
# 1. 拿 token（无需认证）
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' \
  -d '{"sub":"alice","tenant":"acme","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# 2. 查身份 → 200
curl -s localhost:8000/auth/whoami -H "authorization: Bearer $TOKEN"
# {"subject":"alice","tenant":"acme","scopes":["chat"],"anonymous":false}

# 3. 不带 token → 401 missing_credential
curl -s -i localhost:8000/auth/whoami | head -1

# 4. scope 不足 → 403 forbidden
NOCHAT=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"bob","scopes":["read"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
curl -s -X POST localhost:8000/echo -H "authorization: Bearer $NOCHAT" \
  -H 'content-type: application/json' -d '{}'
# {"error":{"code":"forbidden",...}}

# 5. 看用量
curl -s localhost:8000/usage -H "authorization: Bearer $TOKEN"
```

---

## 三个刻意为之的设计

### 密钥随机生成，不写死

```python
resolved = secret or secrets.token_urlsafe(32)
```

写死的 demo 密钥一进仓库就成了公开密钥——那正是架构 §6.3 点名的「密钥默认值」
问题的来源。代价是重启后旧 token 失效，这反而顺便演示了 401。

### 公开端点自己限流

`/auth/dev-token` 在 `public_paths` 里，认证层不会碰它，也就**绕过了认证里的限流**。
所以它自己调 `limiter.allow(rate_key(None, ip=...))` 补一道——匿名端点不限流
等于给了一个免费的 CPU 消耗入口。

### 不验证请求体结构就用

`_as_object` 把非对象 body 明确拒绝（400）而不是 `str()` 后继续。

---

## 已知限制

| 项 | 说明 |
|---|---|
| 标准库 ASGI 宿 | 每请求一个 `asyncio.run`，并发差；只用于本地 |
| 无持久化 | meter 与限流桶都在内存，重启清空 |
| 无真实模型调用 | 36 项里的对话/执行链需要模型 provider，demo 不配（会需要真实 API key） |
| dev-token 无鉴权 | 生产必须删掉这个端点 |
