# 16 MCP 客户端与回放测试

## 本章目标

两件事：**让 agent 用上别人提供的 MCP 工具**，以及**让测试不依赖真模型**。

**本章结束你有**：一条 stdio MCP 连接、工具自动变成 `ToolSpec`；以及一份录好的 tape，
CI 里回放它，不需要 API key。

---

## 16.1 MCP 有两个方向，别混

| 方向 | 你是 | 用哪个 |
|---|---|---|
| 服务端 | 把能力暴露给 Claude/Cursor | `gateway.mcp`（第 13 章） |
| **客户端** | **去用别人提供的工具** | **`agentkit.mcp`（本章）** |

本章是第二个：你的 agent 去调一个外部 MCP server 的工具（比如文件系统、数据库、
某个 SaaS 的官方 MCP）。

## 16.2 生命周期：宿主级，不是调用级

```python
from apexpilot.agentkit.mcp import MCPClient, StdioTransport

transport = StdioTransport(["npx", "-y", "@modelcontextprotocol/server-filesystem", "/data"])
client = MCPClient(transport, name="fs")
```

**一条 `MCPClient` = 一条会话，归宿主所有**：应用启动时建、进程退出时关。

不要每次 agent 调用都新建一个——stdio 传输背后是**一个长驻子进程**，每次新建等于每轮
重启一个进程，启动开销（npx 拉包、握手）会摊到每次请求上。

```python
# 推荐：上下文管理器保证关闭
async with MCPClient(transport, name="fs") as client:
    specs = await mcp_tools(client)
```

`name` 参数不只是标签，**它同时是工具 id 的命名空间**：`mcp:<name>.<tool>`。所以接两个
MCP server 时名字必须不同，否则工具 id 会撞。

## 16.3 三种传输

```python
from apexpilot.agentkit.mcp import (
    StdioTransport, StreamableHttpTransport, LegacySseTransport,
)

StdioTransport(["npx", "-y", "...", "/data"])                     # 子进程，本地工具
StreamableHttpTransport("https://mcp.example.com/mcp")            # 单端点，推荐
LegacySseTransport("https://old.example.com/sse")                 # 旧版，兼容用
```

| 传输 | 特点 |
|---|---|
| stdio | 最稳、最常用；子进程死在你的机器上，注意沙箱（第 12 章） |
| Streamable HTTP | 单端点；客户端自己维护 `Mcp-Session-Id` |
| 旧版 SSE | 两段式；新项目别选 |

`StdioTransport` 还接 `env` / `cwd`——给子进程配凭证（比如 `GITHUB_TOKEN`）就走 `env`，
**别写成命令行参数**，命令行在 `ps` 里全世界可见。

## 16.4 工具自动变成 ToolSpec

```python
from apexpilot.agentkit.mcp import mcp_tools

specs = await mcp_tools(client)                  # 全部
specs = await mcp_tools(client, only=("read_file", "list_dir"))   # 白名单
agent = Agent(name="ops", model=m, tools=[*my_local_tools, *specs])
```

`mcp_tools` 会调一次 `list_tools` 然后把每个远端工具包成 `ToolSpec`，id 是
`mcp:<client.name>.<远端工具名>`。实测：

```
工具 id: ['mcp:ops.echo', 'mcp:ops.fail', 'mcp:ops.boom', 'mcp:ops.slow']
```

**白名单（`only`）几乎总该用。** 一个 MCP server 可能暴露几十个工具（包括写文件、执行
命令），全挂给 agent 等于让它自由发挥。这和 Linux 权限一个道理：给最小集合。

## 16.5 四类错误要分清

```python
from apexpilot.agentkit.mcp import (
    MCPConnectionError, MCPProtocolError, MCPTimeoutError, MCPToolError,
)
```

| 错误 | 含义 | 该做什么 |
|---|---|---|
| `MCPConnectionError` | 子进程起不来 / 连接断了 | 检查命令、网络；重连 |
| `MCPTimeoutError` | 超时 | 调大 `timeout` 或接受失败 |
| `MCPProtocolError` | JSON-RPC 不成立（方法不存在、握手失败） | 客户端 bug 或版本不匹配 |
| `MCPToolError` | **工具业务上失败了**（`isError=true`） | 把消息给模型看，让它决定下一步 |

第四类最关键：**`MCPToolError` 不是故障，是工具的正常回复**。文件不存在、SQL 报错都属于
这类，应该把内容回给模型，而不是让整个 agent 崩掉。实测：

```
业务失败: MCPToolError | MCP 工具 fail 执行失败：炸了
```

前两类是「调不通」，后两类是「调通了但结果不对」，处理方式完全不同——把它们合成一个
`Exception` 是很多 MCP 接入后来长不出错误恢复的原因。

## 16.6 回放：怎么知道改了 prompt 没退化

现实问题：整了一套 prompt，发现某句话改了之后输出更好，但你不知道**别的场景有没有变差**。

每次改都真打模型跑一遍全量？两个问题：花钱、不稳定（模型本身有随机性，你分不清是改坏了
还是这次采样运气不好）。

解法：**把模型调用录下来，之后用录像回放**。

```python
from apexpilot.agentkit.replay import MemoryTapeStore, TapeMode, TapeProvider

store = MemoryTapeStore()
provider = TapeProvider(real_provider, store, mode=TapeMode.RECORD)
result = app.run({"input": "查一下 api"})        # 这一次是真打模型，结果被录下
```

## 16.7 三档模式

```python
from apexpilot.agentkit.replay import TapeMode

TapeMode.RECORD    # 总是打真实模型并覆盖已有 tape
TapeMode.REPLAY    # 只放，miss 报错。CI 用，不需要真实供应商
TapeMode.AUTO      # 有则放，无则录
```

| 模式 | 用在哪 | 代价 |
|---|---|---|
| `RECORD` | 本地改完 prompt，重录一份基线 | 花钱 |
| `REPLAY` | **CI / 回归测试** | 只能测已录过的路径 |
| `AUTO` | 开发期顺手录 | **测试会依赖磁盘状态**，CI 里别用 |

`AUTO` 的坑写清楚：第一次跑录，第二次跑放——意味着同一个测试在「新机器」和「老机器」上
行为不同，而且录进去的那条会悄悄变成"预期"。**CI 一律 `REPLAY`**。

`REPLAY` 模式有个额外好处：**`wrapped` 可以传 `None`**，也就是不需要真实供应商、不需要
API key，CI 里能跑。

## 16.8 回放的一个必填参数

```python
provider = TapeProvider(None, store, mode=TapeMode.REPLAY, model_id="openai:gpt-4o")
```

`model_id` **在回放时必须显式传**，否则：

```
TypeError: model_id 不能为空：它是 tape 主键的一部分，写错就会永远 miss
```

原因：回放时 `wrapped=None`，`model_id` 推不出来。而 tape 的主键是「请求内容哈希 +
model_id」——写错一个字符就永远 miss，而 miss 的表现是「所有测试都回放失败」，很难第一
时间想到是拼写问题。

顺带一条设计细节：`TapeEntry.key` 是**请求内容的哈希，不含任何时间信息**。把时间戳放进
主键的话，命中率永远是 0。

## 16.9 比对两次运行的状态

录放只能保证「调模型那一层」一样，图本身的执行结果对不对要靠 `verify_replay`：

```python
from apexpilot.agentkit.replay import DeterminismPolicy, verify_replay

report = verify_replay(
    {"plan": {"n": 1}, "work": {"r": ["a"]}},      # 原始运行的各节点状态
    {"plan": {"n": 1}, "work": {"r": ["a"]}},      # 回放运行的
)
report.ok          # True
```

判定口径由 `DeterminismPolicy` 控制：

```python
DeterminismPolicy(
    ignore=frozenset({"ts", "request_id"}),    # 按名字匹配任意层级，永不参与比较
    normalizers={"updated_at": lambda v: None}, # 归一化后再比（值仍参与比较）
    float_tolerance=0.0,                        # 默认精确相等
    max_mismatches=50,
)
```

最值得说的是 **`float_tolerance` 默认是 `0.0`**：「差不多相同」不是重放一致性，是另一个
（更弱的）保证。要容忍浮点误差必须显式写，让它成为一个可见的决定。

**缺节点和多节点都算不一致**：缺节点说明重跑没跑到那一步，多节点说明图本身变了——两种
都不是「结果相同」。

## 16.10 验证

MCP 客户端（stdio 连到一个假 server）：

```
server_info: {'name': 'fake-mcp', 'version': '0.1.0'}
protocol  : 2024-11-05                       ← 跟随服务端协商出来的版本
工具 id   : ['mcp:ops.echo', 'mcp:ops.fail', 'mcp:ops.boom', 'mcp:ops.slow']
echo 调用 : hi
业务失败  : MCPToolError | MCP 工具 fail 执行失败：炸了
```

录放：

```
录制: 真实调用 = 1 | 内容 = 巡检结论：正常
回放: 真实调用 = 1 | 内容 = 巡检结论：正常      ← 回放没有再打模型
两次一致: True
未录制的请求: TapeMissError | tape 未命中 key=75b6b136... model=fake:model-v1
```

第二行是这一章的核心：**回放时真实调用次数没有增加**，说明它真的一次都没碰供应商。

状态比对：

```
一致 : True | compared= ('plan', 'work')
不一致: False | mismatches= 1 | missing_in_replay= ('work',)
缺节点算不一致: False
忽略 ts 后一致: True
```

## 16.11 现在你的项目能做什么

- 能接外部 MCP server，工具自动变成 `ToolSpec`，白名单可控；
- 四类 MCP 错误分清，工具业务失败不会让 agent 崩；
- 模型调用可录可放，CI 不需要 API key；
- 回放能比对整图状态，缺节点/多节点都算不一致；
- 时间戳这类噪声用 `ignore` 排除，浮点容差必须显式开。

> 🧪 **这一章只有能力面板、没有端到端方案**：MCP 客户端需要真实起一个 server 子进程，不适合在浏览器里一键跑。点着看的部分在能力面板 → `mcp.client` / `mcp.tools.list` / `mcp.tools.call`。

## 下一章

所有能力都到位了。但「能跑」和「能上线」是两件事——最后一章把前面所有验收点合成一份
清单，逐项确认，然后交付。
👉 [17 上线](17-launch.md)
