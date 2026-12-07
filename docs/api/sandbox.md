<!-- 本文件由 workbench/scripts/gen-docs.mjs 从 workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# sandbox

共 2 项：可用 2。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [沙箱能力矩阵](#sandboxcapabilities) | 可用 | 列出每个沙箱实现**实际**强制了哪些限制，以及没强制的原因。 |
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
