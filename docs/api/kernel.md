<!-- 本文件由 workbench/scripts/gen-docs.mjs 从 workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# kernel

共 4 项：可用 4。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [应用工厂与生命周期](#kernelapp-factory) | 可用 | create_app(Settings) 构建一个 app 实例，startup/shutdown 管理生命周期；不启动端口、不连库、不读环境变量。 |
| [多实例隔离](#kernelinstance-isolation) | 可用 | 同进程内两个 app 的事件总线、工具注册表、策略、任务队列、模型缓存、模块清单各自独立，互不可见。 |
| [策略判定](#policycheck) | 可用 | 用三条内置规则（拒匿名 → 需 scope → 租户归属）判定一次操作，返回放行与否、命中的规则，以及拒绝理由。 |
| [租户分域键](#policytenant) | 可用 | 取当前请求的分域键——isolated 拓扑返回 app_id，shared 拓扑返回主体的 tenant_id。 |

---

<a id="kernelapp-factory"></a>

### 应用工厂与生命周期

- 标识：`kernel.app-factory`
- 状态：**可用**

**是什么。** create_app(Settings) 构建一个 app 实例，startup/shutdown 管理生命周期；不启动端口、不连库、不读环境变量。

**解决什么。** 让「同一个进程里跑多个 app」成为构造上的事实而不是约定——每次调用都新建全部容器。

**不做什么。** 不做依赖注入容器（参数直接传），不管理进程级资源（端口、日志 handler、信号由宿主负责）。

#### SDK 用法

```python
# 顶层包只导出 __version__（import 零副作用 + 分层入口），内核入口在 apexpilot.kernel
from apexpilot.kernel import create_app, Settings

app = create_app(Settings(app_name="demo", env="test"))
app.startup()
try:
    ...  # 使用 app.ctx 下的容器
finally:
    app.shutdown()
```

#### HTTP 用法

```bash
# 嵌入式形态没有 HTTP 接口；网关形态由 gateway 提供，
# 尚未实现，届时本段会补上启动命令与健康检查地址。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `app_name` | `string` | 否 | 新建应用的名字；留空用 demo-factory。非法配置（空 app_name）由内置演示触发<br>例：`"demo-factory"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `app` | `App` | 否 | 持有 AppContext 与可选 router 的实例 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `SETTINGS_INVALID` | 配置非法（空 app_name、prod 下 debug=true 等） | 传入 Settings(app_name="") 并 startup |

相关：`kernel.instance-isolation`

<a id="kernelinstance-isolation"></a>

### 多实例隔离

- 标识：`kernel.instance-isolation`
- 状态：**可用**

**是什么。** 同进程内两个 app 的事件总线、工具注册表、策略、任务队列、模型缓存、模块清单各自独立，互不可见。

**解决什么。** 插件生态要求「一个宿主进程里装多个应用」时，任何共享可变状态都会让 A 的改动泄漏到 B，且极难复现。

**不做什么。** 不隔离进程级资源（端口、根 logger、事件循环）——那是宿主的；也不做跨进程隔离。

#### SDK 用法

```python
# 顶层包只导出 __version__（import 零副作用 + 分层入口），内核入口在 apexpilot.kernel
from apexpilot.kernel import create_app, Settings

a = create_app(Settings(app_name="a", env="test"))
b = create_app(Settings(app_name="b", env="test"))
a.ctx.tool_registry.register("module:x.echo", lambda: "A")

assert not b.ctx.tool_registry.has("module:x.echo")   # 互不可见
```

#### HTTP 用法

```bash
# 无 HTTP 接口。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `app_count` | `integer` | 否 | 同时创建的实例数<br>例：`2` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `isolated` | `boolean` | 否 | 六项容器是否全部互不可见 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `APP_STATE_ERROR` | 已 shutdown 的 app 再次 startup | 先 shutdown() 再 startup() |

相关：`kernel.app-factory`

<a id="policycheck"></a>

### 策略判定

- 标识：`policy.check`
- 状态：**可用**

**是什么。** 用三条内置规则（拒匿名 → 需 scope → 租户归属）判定一次操作，返回放行与否、命中的规则，以及拒绝理由。

**解决什么。** 「有引擎没规则」等于没有权限——PolicyEngine 早就在，但装配的人得自己从零写，写错的地方没人能发现。这一组规则的共同点是拒得有理由：缺哪个 scope、资源属于谁、主体属于谁，都写在返回里。最关键的一条是租户归属：调用方没在 context 里声明资源归属时，规则是拒绝而不是放行——「忘了填」和「确认它属于我」在数据上无法区分，fail-closed 是唯一安全的方向。面板上把 resource_tenant 从 acme 改成 globex 或干脆留空，三种结果都能看到。

**不做什么。** 不做规则 DSL（表达式求值 + 错误定位 + 无 IDE 补全，换来的只是「不用重启改策略」，而那个需求的真解是配置中心）；不做 RBAC/ABAC 框架（要角色继承、策略树、审计报表的应该接 Casbin/OPA）；不改 PolicyEngine 的 fail-closed 语义（无规则=拒绝是对的，只补一个 AllowAll 让「确认不限」可以表达）。

#### SDK 用法

```python
from apexpilot.kernel import Action, PolicyEngine, Principal
from apexpilot.kernel.policy_rules import DenyAnonymous, RequireScope, TenantMatch

engine = PolicyEngine("shop")
for rule in (DenyAnonymous(), RequireScope("order:read"), TenantMatch()):
    engine.add_rule(rule)

alice = Principal("alice", tenant_id="acme", scopes=frozenset({"order:read"}))
print(engine.evaluate(alice, Action("order", "read", {"resource_tenant": "acme"})).allowed)
# True
print(engine.evaluate(alice, Action("order", "read", {"resource_tenant": "globex"})).allowed)
# False
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","tenant":"acme","scopes":["admin"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/policy/check -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"resource":"order","verb":"read","resource_tenant":"acme"}'
# => {"allowed":true,"policy":"deny_anonymous、require_scope、tenant_match",...}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `resource` | `string` | 是 | 被请求的资源，如 order / admin<br>例：`"order"` |
| `verb` | `string` | 是 | 动作，如 read / write<br>例：`"read"` |
| `resource_tenant` | `string` | 否 | 资源归属租户。留空就演示「缺归属字段被拒」——规则不猜，缺就拒<br>例：`"acme"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `allowed` | `boolean` | 否 | 是否放行 |
| `policy` | `string` | 否 | 命中的规则名（多条用顿号连接） |
| `reason` | `string` | 否 | 拒绝理由。含缺的 scope、资源租户与主体租户 |
| `principal` | `object` | 否 | 当前身份：subject / tenant / scopes / anonymous |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_401` | 未携带凭证 | 清掉登录态后运行 |

相关：`policy.tenant`、`auth.whoami`

<a id="policytenant"></a>

### 租户分域键

- 标识：`policy.tenant`
- 状态：**可用**

**是什么。** 取当前请求的分域键——isolated 拓扑返回 app_id，shared 拓扑返回主体的 tenant_id。

**解决什么。** 这是 Q-12 两种租户拓扑的收敛点。业务代码不该写 `if isolation == "shared"`：那个分支会出现在几十个地方，而漏写一处就是串数据（用户 A 看到用户 B 的记忆）。收敛成 ctx.tenant_key(principal) 之后，「漏写」不可能发生——你没得选。另一个刻意的行为：shared 下主体没有租户时直接抛 AppStateError，不返回空串。空串会变成一张所有租户共享的表，那是这种设计能造成的最坏结果。

**不做什么。** 不做租户切换中间件（从请求里解析租户是宿主的事——token 里有什么、header 里有什么，SDK 不知道）；不做自动 SQL 注入（Q-12 明确不承诺，裸 SQL 千变万化，静态注入做不好就是假安全）；不在 app 级上下文上挂 tenant 属性（租户是请求级的，挂个恒定值只会在 shared 下给出错误答案）。

#### SDK 用法

```python
from apexpilot.kernel import AppContext, Settings

# isolated（默认）：一租户一实例
ctx = AppContext(app_id="app-1", settings=Settings(app_name="x"))
print(ctx.tenant_key())          # 'app-1'

# shared：一实例多租户
shared = AppContext(
    app_id="app-2",
    settings=Settings(app_name="y", isolation="shared", tenant_isolation="app_managed"),
)
print(shared.tenant_key(principal))   # 'acme'
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","tenant":"acme","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s localhost:8000/policy/tenant -H "authorization: Bearer $TOKEN"
# demo 默认 isolated => {"isolation":"isolated","tenant_key":"apexpilot-demo"}
# 用 APEX_DEMO_ISOLATION=shared 重启后 => {"isolation":"shared","tenant_key":"acme"}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `token` | `string` | 否 | 留空用试验台登录态<br>例：`"（留空，用登录态）"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `isolation` | `string` | 否 | 当前 app 的租户拓扑：isolated / shared |
| `tenant_key` | `string` | 否 | 分域键。shared 下主体无租户时为 null（错误在 error 字段） |
| `subject` | `string` | 否 | 当前主体 id |
| `error` | `string` | 否 | shared 下主体无租户时的报错。**不会退回空串** |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_401` | 未携带凭证 | 清掉登录态后运行 |

相关：`policy.check`、`memory.recall`
