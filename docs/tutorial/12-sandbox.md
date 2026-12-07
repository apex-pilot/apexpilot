# 12 沙箱

## 本章目标

给工具执行加一条边界，并且**知道这条边界到底防住了什么**。

**本章结束你有**：外部工具在受限环境里跑，超时会被杀、输出会被截断，
而且你能准确说出「这个配置防住了哪几类事故」。

---

## 12.1 先破一个幻觉

「工具在我自己的进程里跑，但我给它加了超时和 try/except，所以是安全的」——不是。

进程内执行意味着工具和你的代码共享：

- 内存（能读到你的 API key 变量、数据库连接串）
- 文件系统（能改你的配置、删你的日志）
- 网络（能往外发数据）
- 进程（能 fork、能读 `/proc`）

`try/except` 只能接住异常，接不住 `os._exit(0)`，也拦不住「工具把 3GB 数据读进内存」。

框架默认**不启用沙箱**：

```python
Agent(name="ops", model=m, tools=[...])          # 不传 sandbox：旧行为，直接调用
Agent(name="ops", model=m, tools=[...], sandbox=SubprocessSandbox())   # 显式开
```

这是故意的：**假装默认有隔离比没有隔离更危险**。给一个「看起来有沙箱」的默认值，使用者
就不会去配真的隔离，出事时才发现那层是假的。

## 12.2 四档隔离，实测能力对照

```python
from apexpilot.agentkit.sandbox import (
    DockerSandbox, InProcessSandbox, SubprocessSandbox,
)
```

各实现 `capabilities()` 的真实输出：

```
InProcessSandbox   inprocess  inprocess: wall,output
    note: 同进程执行：不防恶意代码，不隔离网络与文件系统
    note: 并发上限 4（排队，不拒绝）

SubprocessSandbox  process    process: cpu,wall,output,file,proc
    note: 本平台不支持内存上限（darwin 上 RLIMIT_AS 设不上），memory_bytes 请求了也不生效
    note: 不做网络隔离：要 network=none 请用容器实现
    note: 工具必须可按 module:qualname 重新 import，闭包会被拒绝

DockerSandbox      container  container: cpu,wall,mem,output,file,proc,net,fs
    note: 镜像 alpine:3.20；网络 none；根文件系统只读
    note: 容器内按函数自身的 __module__ + __qualname__ 定位工具，镜像里必须有同一份代码
    note: 显存/GPU 不在限制项内：需要时用 extra_args 透传 --gpus
```

整理成表：

| 档 | isolation | 强制 | 不防 |
|---|---|---|---|
| `InProcessSandbox` | `inprocess` | wall、output | **连 cpu 都不限**，不防恶意代码、不隔离网络/文件系统 |
| `SubprocessSandbox` | `process` | cpu、wall、output、file、proc | 内存（见下）、网络 |
| `DockerSandbox` | `container` | 全部八项（含 mem、net、fs） | GPU 显存（可用 `extra_args` 透传） |
| `MicroVMSandbox` | `microvm` | 需要凭据/命令启动 | — |

**`InProcessSandbox` 只给了超时和输出截断**，它不是隔离，只是「别把宿主拖死」的最低限度。
名字里的 `Sandbox` 容易让人误判，看能力表才不会。

## 12.3 为什么要如实报告，而不是「尽量都做」

看 `SubprocessSandbox` 那条 note：

```
本平台不支持内存上限（darwin 上 RLIMIT_AS 设不上），memory_bytes 请求了也不生效
```

这就是 `capabilities()` 存在的全部理由：**你传了 `memory_bytes=512*1024*1024`，
在这台 Mac 上它不生效**。如果框架静默忽略，你会以为内存有限制，等到一个工具把机器吃满
才发现——而且完全不知道为什么。

`notes` 是降级原因的**唯一载体**，不是装饰。规则是：任何一个 `False` 都必须配一条 note
说明为什么，否则运维只会看到「内存限制没生效」，分不清是平台限制还是自己配错了。

同一件事在 Linux 上就是 `True`。所以**沙箱能力要在部署环境里验证**，不能在你本机验完
就上线。

## 12.4 资源上限：默认值只给一个

```python
from apexpilot.agentkit.sandbox import Limits

limits = Limits(
    cpu_seconds=30,
    wall_seconds=60,          # 墙钟：sleep 也算
    memory_bytes=512 * 1024 * 1024,
    max_output_bytes=64 * 1024,   # 默认就是 64KB
    max_file_bytes=None,
    max_processes=16,
)
```

`None` 表示不限。默认只给 `max_output_bytes`，理由很具体：**一个没有上限的返回值可以把
宿主的日志、网络和下游解析一起拖垮**。一个工具返回 500MB 的 JSON，你的日志先炸，然后
解析器把内存吃满。64KB 对工具返回值已经足够宽。

`0` 或负数不是「限制得很紧」，是「一启动就死」，所以在构造期就报错——比在子进程里表现成
「随机被杀」好排查得多。

`cpu_seconds` 和 `wall_seconds` 要分开理解：一个 `sleep(3600)` 的工具 CPU 时间是 0，
但墙钟是一小时。两个都得设。

## 12.5 一个隐形的约束：工具必须能被重新 import

`SubprocessSandbox` 的第三条 note：

```
工具必须可按 module:qualname 重新 import，闭包会被拒绝
```

原因很直接：子进程是**新进程**，函数对象传不过去，只能传「模块名 + 限定名」让它自己
import 一遍。所以：

```python
def make_tool(prefix: str):        # 工厂返回闭包 —— 子进程里 import 不到
    def tool(q: str) -> str:
        return f"{prefix}{q}"
    return tool

@tool_def(id="query", ...)         # 模块级函数 —— 可以
async def query_logs(q: str) -> str:
    ...
```

`DockerSandbox` 更严格：**镜像里必须有同一份代码**。容器里 import 的是镜像中的那份，
不是你宿主机上刚改过的那份——调试时会遇到「本地改了没生效」，因为跑的是镜像里的旧代码。

## 12.6 接进去

```python
from apexpilot.agentkit.sandbox import SandboxRegistry

registry = SandboxRegistry()          # 内置 inprocess、subprocess 两档
agent = Agent(name="ops", model=m, tools=(query_logs,), sandbox=registry.resolve("subprocess"))

# MCP server 提供的工具同样受限（第 16 章）
server = MCPServer(..., sandbox=registry.resolve("subprocess"))
```

`resolve` 拿名字换实例，写错名字会明确告诉你有哪些：

```
SandboxError: 未知的沙箱 'docker'（可用：inprocess、subprocess）
```

**默认只预装两档**（`inprocess`、`subprocess`）——Docker 和 microVM 要自己注册，因为它们
各自带额外依赖（docker SDK、虚拟机凭据）。不预装是为了让「import 就能用」这件事不被破坏：

```python
from apexpilot.agentkit.sandbox import DockerSandbox

registry.register(DockerSandbox(image="python:3.12-slim"))   # 名字取自实例的 .name
agent = Agent(name="ops", model=m, tools=(query_logs,), sandbox=registry.resolve("docker"))
```

两个细节：

- `register(instance)` 只收实例，名字从 `instance.name` 取；要覆盖同名实现必须写
  `override=True`。强制显式是有理由的：**被覆盖的往往是隔离更强的那个**（容器被换成进程内），
  静默生效等于悄悄降级。
- `resolve` 写错名字**不回退到默认**，直接报错。同理——静默用上另一个沙箱，隔离强度可能
  差一整级，而调用方完全无感。

沙箱是**每工具执行一次**的边界，不是每 agent 一次：同一 agent 调 10 次工具，10 次都各自
受限，挂一个不污染其他的。

⚠️ 一个隐藏约束：`SubprocessSandbox` 要求工具能按 `module:qualname` 重新 import（见 12.5），
所以 `tools=` 传的必须是模块级函数，不能是 lambda 或工厂返回的闭包。

## 12.7 上线前必须做的三件事

1. **在目标环境跑一遍 `capabilities()`**，把 `summary()` 记进部署文档。本机能防住内存，
   K8s 里未必；
2. **每条 `False` 都要有对应的接受理由**。比如「不隔离网络，因为工具只读内网 metrics，
   且内网已做出口管控」——写下来，别只放在脑子里；
3. **用一个故意超限的工具验一次**（`sleep(7200)`、返回 10MB 字符串、fork 100 个进程），
   确认真的被杀掉、被截断。只配没验，等于没配。

## 12.8 现在你的项目能做什么

- 工具执行有显式边界，默认不开、开就必须说清防什么；
- 四档隔离可按工具选，能力差异有机器可读的报告；
- 资源上限六项，超时/超量会被杀或截断；
- 平台限制（如 macOS 无内存上限）会明确写在 `notes` 里，不会静默失效。

> 🧪 **可以点着看**：`cd workbench && npm run dev` → 「使用方案」→ **⑦ 沙箱：管住工具在哪跑**

## 下一章

到这里，agent 能查、能编排、能等人批、能定时跑、工具也关在笼子里了——但**它只有一个入口**：
你自己的 Python 代码。客户要用 HTTP 调、要让别的智能体用 A2A 调、要让 Claude 用 MCP 调，
三条协议各有各的坑。下一章一次开三个门。
👉 [13 三个门面](13-surfaces.md)
