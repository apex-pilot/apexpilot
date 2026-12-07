<!-- 本文件由 sdk/workbench/scripts/gen-docs.mjs 从 sdk/workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# sandbox

共 3 项：可用 3。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [沙箱能力矩阵](#sandboxcapabilities) | 可用 | 列出每个沙箱实现**实际**强制了哪些限制，以及没强制的原因。 |
| [沙箱出口网关（能出网，但只许出到白名单）](#sandboxegress) | 可用 | 给沙箱容器定一条出口白名单——命中就放行，未命中一律 403。Docker 后端会把容器网络切到 bridge 并注入 HTTP_PROXY/HTTPS_PROXY，容器只能走代理，代理按策略判定后转发。 |
| [跨进程实测](#sandboxprobe) | 可用 | 让子进程沙箱真的把 demo.echo 搬到另一个进程里执行，返回结果与耗时。 |

---

<a id="sandboxcapabilities"></a>

### 沙箱能力矩阵

- 标识：`sandbox.capabilities`
- 状态：**可用**

**是什么。** 列出每个沙箱实现**实际**强制了哪些限制，以及没强制的原因。

**解决什么。** 沙箱的核心价值是可替换（进程内 / 子进程 / Docker / microVM 四个实现的 execute 签名一模一样），而可替换性一旦成立，调用方就再也无法从代码里看出实现在防什么——子进程做不到 network=none，Docker 没有 rlimit，macOS 连内存上限都设不上。只返回成功/失败的话，上层唯一的判据就变成「配了沙箱 = 安全」，而赌输的表现是「以为隔离了网络，实际没有」。

**不做什么。** 不做策略选择（「什么时候用哪个」是宿主的策略，SDK 只提供名字表）；不内置 Docker / microVM 实现（两者都要求外部守护进程与镜像，做进 SDK 就把「零依赖可嵌入」变成假的）；不做跨实现的性能对比（那不是能力，是基准测试）。

#### SDK 用法

```python
from apexpilot.agentkit.sandbox import SandboxRegistry

registry = SandboxRegistry()   # 内置 inprocess / subprocess
for name in registry.names():
    caps = registry.resolve(name).capabilities()
    print(name, "->", caps.summary())
    for note in caps.notes:
        print("   ", note)

# inprocess -> inprocess: wall,output
#     同进程执行：不防恶意代码，不隔离网络与文件系统
# subprocess -> process: cpu,wall,output,file,proc
#     本平台不支持内存上限（darwin 上 RLIMIT_AS 设不上），memory_bytes 请求了也不生效
#     不做网络隔离：要 network=none 请用容器实现

# 宿主注入自己的实现：实现 name / capabilities() / execute() 三个成员即可
# registry.register(DockerSandbox(image="python:3.11-slim"))
# caps = registry.resolve("docker").capabilities()
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && PYTHONPATH=examples python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s localhost:8000/sandbox -H "authorization: Bearer $TOKEN"
# => {"sandboxes":[{"name":"subprocess","isolation":"process",
#      "summary":"process: cpu,wall,output,file,proc",
#      "enforced":{"cpu_seconds":true,"memory_bytes":false,"network_isolated":false,...},
#      "notes":["本平台不支持内存上限（darwin 上 RLIMIT_AS 设不上）..."]}]}
```

#### 输入

无输入参数。

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `sandboxes[].name` | `string` | 否 | 实现名。内置 inprocess / subprocess，其余由宿主注册 |
| `sandboxes[].isolation` | `string` | 否 | 隔离级别：inprocess / process / container / microvm |
| `sandboxes[].summary` | `string` | 否 | 一行摘要，如 process: cpu,wall,output,file,proc |
| `sandboxes[].enforced` | `object` | 否 | 逐项布尔，说明该实现**真的**强制了哪些限制 |
| `sandboxes[].notes` | `array` | 否 | 降级原因。平台限制（macOS 无内存上限）与配置差异都在这里 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_401` | 未携带凭证 | 清掉登录态后运行 |

相关：`sandbox.probe`

<a id="sandboxegress"></a>

### 沙箱出口网关（能出网，但只许出到白名单）

- 标识：`sandbox.egress`
- 状态：**可用**

**是什么。** 给沙箱容器定一条出口白名单——命中就放行，未命中一律 403。Docker 后端会把容器网络切到 bridge 并注入 HTTP_PROXY/HTTPS_PROXY，容器只能走代理，代理按策略判定后转发。

**解决什么。** 原来只有两个极端：network=none 全断网（工具里凡是要下载依赖的都废了）或 bridge 全通（能把宿主内网扫一遍）。中间态才是绝大多数真实部署要的。而且「空策略 = 不限」是安全默认值的反面——这里空策略即全拒绝（fail-closed）。

**不做什么。** 不做 TLS 中间人、不做流量审计、不做速率限制——EgressProxy 是可运行的最小默认实现，不是经审计的生产代理，生产建议换成成熟代理并复用 EgressPolicy；不覆盖子域名预览路由（那绑定宿主的域名与 TLS 配置）。

#### SDK 用法

```python
from apexpilot.agentkit import EgressPolicy, EgressProxy, DockerSandbox

policy = EgressPolicy.from_mapping({"allow": [
    {"host": "api.openai.com", "port": 443},
    {"host": "*.npmjs.org"},
    {"host": "10.0.0.0/8"},
]})

proxy = EgressProxy(policy)
await proxy.start()
proxy.url  # 'http://127.0.0.1:52341'，喂给容器环境变量

box = DockerSandbox(
    "my-image",
    egress=policy,
    egress_proxy_url=proxy.url,   # 不给这个会构造期报错，避免运行期静默全通
)
box.capabilities().egress_restricted  # True

# 判定也可以单独用（不启代理）：
policy.allows("api.openai.com", 443)  # True
policy.allows("evil.example.com", 443)  # False
```

#### HTTP 用法

```bash
本能力是构造参数而非端点：宿主在创建沙箱时传 EgressPolicy 即可。若要对最终用户暴露，建议做成 POST /sandbox/run 的一个 egress 字段，由网关按策略校验后透传，不要单独开一个「改白名单」的端点（那等于把出口控制权交给调用方）。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `allow` | `array<object>` | 是 | 白名单端点。host 支持精确域名 / *.子域 / CIDR / *；port 缺省表示任意端口<br>例：`"[{\"host\": \"api.openai.com\", \"port\": 443}]"` |
| `allow_dns` | `boolean` | 否 | 是否允许主机名触发 DNS 解析。关掉后只能访问 IP 字面量<br>例：`"true"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `allows` | `boolean` | 否 | 目标是否放行。空策略恒为 false |
| `denied_count` | `integer` | 否 | 代理累计拒绝的连接数——判断「白名单是不是配少了」 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `EGRESS_DENIED` | 目标未命中白名单 | 把 allow 清空后请求任意地址 |
| `SANDBOX_ERROR` | 启用了 egress 但没给 egress_proxy_url | 只传 egress= 不传 egress_proxy_url |

相关：`sandbox.capabilities`、`sandbox.probe`

<a id="sandboxprobe"></a>

### 跨进程实测

- 标识：`sandbox.probe`
- 状态：**可用**

**是什么。** 让子进程沙箱真的把 demo.echo 搬到另一个进程里执行，返回结果与耗时。

**解决什么。** 能力矩阵是**声明**，这一步是**证明**。两者必须能对上——矩阵说「CPU 与文件大小限制生效」，但只有真跑一次才知道这组限制没把自己一刀砍死（比如内存上限配得太紧，import 阶段就崩）。声明与实测分开看，才能区分「没配」和「配错了」。

**不做什么。** 不做压力测试（并发与长稳是另一件事）；不在面板上演示破坏性样例（拒绝闭包、超时杀孙进程这些在 SDK 测试里验，放面板上会被当成模板抄走）；不比较不同实现的耗时（那不是能力，是基准测试）。

#### SDK 用法

```python
import asyncio

from apexpilot.agentkit.sandbox import SandboxError, SubprocessSandbox
from apexpilot.agentkit.tool import tool


@tool(id="module:demo.echo", description="原样回显输入文本")
def echo(text: str) -> dict:
    """回显。"""
    return {"echo": text}


result = asyncio.run(SubprocessSandbox().execute(echo, {"text": "hi"}))
print(result.ok, result.value)  # True {'echo': 'hi'}

# 闭包搬不过去：显式拒绝，绝不静默退回进程内执行
def make_closure():
    def inner() -> dict:
        return {}

    return tool(id="module:demo.inner", description="闭包工具")(inner)


try:
    asyncio.run(SubprocessSandbox().execute(make_closure(), {}))
except SandboxError as exc:
    print("被拒绝：", exc)  # 沙箱拒绝执行：工具 module:demo.inner 无法跨进程执行……
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && PYTHONPATH=examples python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/sandbox/probe -H "authorization: Bearer $TOKEN"
# => {"sandbox":"subprocess","ok":true,
#      "value":{"echo":"从另一个进程回来"},"error":null,"duration_ms":98.9}
```

#### 输入

无输入参数。

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `sandbox` | `string` | 否 | 实际使用的实现名（demo 里固定是 subprocess） |
| `ok` | `boolean` | 否 | 工具在子进程里是否执行成功 |
| `value` | `object` | 否 | 工具返回值。跨进程回传后是 JSON 化过的 |
| `duration_ms` | `float` | 否 | 整个过程耗时（含进程启动与 import，所以不会是个位数毫秒） |
| `error` | `string` | 否 | 失败原因；沙箱拒绝执行（如工具不可跨进程）也走这里 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_401` | 未携带凭证 | 清掉登录态后运行 |

相关：`sandbox.capabilities`
