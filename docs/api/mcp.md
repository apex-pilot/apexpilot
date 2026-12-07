<!-- 本文件由 sdk/workbench/scripts/gen-docs.mjs 从 sdk/workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# mcp

共 6 项：可用 4 / 灰度 2。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [MCP 握手](#mcpinitialize) | 可用 | 协商 MCP 协议版本，交换 capabilities 与 serverInfo —— 任何 MCP 客户端连上来的第一条消息。 |
| [MCP 的 OAuth 2.1 授权（授权码 + PKCE）](#mcpoauth) | 可用 | 远程 MCP server 要求 OAuth 时用的客户端：生成带 PKCE(S256) 的授权 URL、用 code 换 token、过期自动刷新，并把 Bearer 头交给 StreamableHttpTransport 的动态 header_provider。 |
| [MCP 调用工具](#mcptoolscall) | 可用 | 按名字调用一个已暴露的工具，返回 content 文本数组与 isError 标志。 |
| [MCP 工具清单](#mcptoolslist) | 可用 | 返回当前对外暴露的工具清单，每项含扁平名、描述与 inputSchema。 |
| [MCP 客户端（连别人的 MCP server）](#mcpclient) | 灰度 | 内置 MCP **客户端**：连上一个 MCP server，把它的工具包成 `ToolSpec` 交给 Agent 用。三种传输共用一份协议核心——stdio（起子进程）、Streamable HTTP（一个端点，响应可能是 JSON 也可能是 SSE）、旧版 HTTP+SSE（POST 只投递，结果从另一条长连接回来）。握手、请求按 id 关联、`tools/list` 自动翻页（nextCursor）、工具快照与 `refresh()`、`tools/call` 结果提取、超时与断链都在这一层。Q-27 上收的扩展面（`resources/list`、`resources/read`、`prompts/list`、`prompts/get`、`sampling/createMessage`）挂在同一个 `MCPClient` 上，单列在 `mcp.extensions` 能力里。 |
| [MCP 扩展面（resources / prompts / sampling / 分页）](#mcpextensions) | 灰度 | Q-27 上收的 MCP 客户端扩展面。`tools/list` 按 nextCursor 通用翻页（21 个工具每页 10 个能取全且无重复，游标回环直接抛错）、工具结果做快照并支持 refresh() 与 notifications/tools/list_changed 自动失效；新增 list_resources / read_resource / list_prompts / get_prompt，对端 capabilities 未声明时本地先拒、不发请求；sampling/createMessage 作为 server → client 的反向请求由 Sampler 处理。 |

---

<a id="mcpinitialize"></a>

### MCP 握手

- 标识：`mcp.initialize`
- 状态：**可用**

**是什么。** 协商 MCP 协议版本，交换 capabilities 与 serverInfo —— 任何 MCP 客户端连上来的第一条消息。

**解决什么。** 版本协商是 MCP 与「自定义 HTTP RPC」唯一的行为差别。服务端认 2025-06-18 / 2025-03-26 / 2024-11-05 三版，认出客户端要的就原样回，不认识就回自己最新的（规范这么要求）。这两条分支不各跑一遍，等接入方换个老客户端才发现，代价是现场排查协议不匹配。

**不做什么。** 不做 session（规范里是 MAY：工具调用无状态、版本协商后也不需要记住，加了只会给客户端多一条「404 就重新 initialize」的失败路径）；不发 notifications/tools/list_changed（清单装配后不变，声明 true 却从不下发，客户端会一直等一个不会来的事件）；不做 resources / prompts / sampling —— 本框架只有工具。

#### SDK 用法

```python
import asyncio

from apexpilot.agentkit.tool import register_tools, tool
from apexpilot.gateway.mcp import MCPServer
from apexpilot.kernel import SUPPORTED_ABI, AppContext, McpExposure, ModuleManifest, Settings


@tool(id="module:demo.echo", description="原样回显输入文本")
def echo(text: str) -> dict:
    """回显。

    Args:
        text: 要回显的文本
    """
    return {"echo": text}


ctx = AppContext(app_id="demo", settings=Settings(app_name="demo").validate())
register_tools(ctx.tool_registry, (echo,))
# 白名单：mcp 不写就是**不暴露**，不是默认全开（Q-11）
ctx.modules.register(
    ModuleManifest(
        id="demo",
        version="0.1.0",
        abi=f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}",
        provides=("demo.echo",),
        mcp=McpExposure(tools=("echo",)),
    )
)
server = MCPServer(specs=(echo,), modules=ctx.modules, registry=ctx.tool_registry)


async def main() -> None:
    reply = await server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
        }
    )
    print(reply["result"]["protocolVersion"])  # 2025-06-18
    print(reply["result"]["capabilities"])  # {'tools': {'listChanged': False}}


asyncio.run(main())
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/mcp \
  -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -H 'accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'
# => {"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18",
#      "capabilities":{"tools":{"listChanged":false}},
#      "serverInfo":{"name":"apexpilot-demo","version":"0.1.0"},
#      "instructions":"demo 工具：echo 回显文本，now 返回服务器时间"}}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `client_name` | `string` | 否 | 上报给服务端的客户端标识，会出现在 initialize 响应的对照里。留空用 apexpilot-workbench<br>例：`"apexpilot-workbench"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `protocolVersion` | `string` | 否 | 协商后的版本。等于请求值，或（请求值不认识时）服务端最新版 |
| `capabilities.tools.listChanged` | `boolean` | 否 | 恒为 false —— 清单装配后不变，服务端不会发变更通知 |
| `serverInfo` | `object` | 否 | 服务端名称与版本 |
| `instructions` | `string` | 否 | 给模型的使用提示；装配时没传就是 null（不是空串） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_401` | 未携带凭证 | 清掉登录态后运行 |
| `HTTP_406` | Accept 缺 text/event-stream | 用 curl 手调时漏掉 accept 头里的 text/event-stream |
| `HTTP_403` | Origin 不被允许 | 从非 localhost 页面的浏览器发起（防 DNS rebinding） |
| `JSONRPC_-32601` | 未知方法 | 把 method 写成 initializeX |

相关：`mcp.tools.list`、`mcp.tools.call`

<a id="mcpoauth"></a>

### MCP 的 OAuth 2.1 授权（授权码 + PKCE）

- 标识：`mcp.oauth`
- 状态：**可用**

**是什么。** 远程 MCP server 要求 OAuth 时用的客户端：生成带 PKCE(S256) 的授权 URL、用 code 换 token、过期自动刷新，并把 Bearer 头交给 StreamableHttpTransport 的动态 header_provider。

**解决什么。** SDK 能握手、能列工具、能调用，但面对一个「先拿 token 再来」的 server，使用者只能自己实现整套授权码流程——而 PKCE、state、刷新、时钟偏差这些细节最容易写错。缺了它，客户端能握手却连不上主流远程 MCP server，是开局就卡。

**不做什么。** 不做授权服务器元数据发现（/.well-known/oauth-authorization-server）；不做动态客户端注册；不做设备码流程——这三项要与具体供应商对齐，硬做通用版更容易出错；不持久化 token（凭证存哪由宿主的 CredentialProvider 决定）。

#### SDK 用法

```python
from apexpilot.agentkit.mcp import MCPClient, OAuthClient, StreamableHttpTransport

oauth = OAuthClient(
    client_id="my-client",
    authorization_endpoint="https://auth.example.com/authorize",
    token_endpoint="https://auth.example.com/token",
    redirect_uri="http://localhost:8080/cb",
    scopes=["mcp"],
)
url, verifier = oauth.authorization_url(state="xyz")   # 把 url 交给浏览器
token = await oauth.exchange(code, verifier)           # 回调拿到 code 后

transport = StreamableHttpTransport(
    "https://mcp.example.com/rpc",
    header_provider=oauth.headers,   # 每次 POST 前取一次，过期自动刷新
)
client = MCPClient(transport)
await client.initialize()
```

#### HTTP 用法

```bash
授权流程天然需要浏览器跳转与回调：宿主需提供 GET /mcp/oauth/start（回 302 到 authorization_url）与 GET /mcp/oauth/callback（拿 code 换 token 后写进 CredentialProvider）。SDK 只负责生成 URL 与换 token，不监听端口。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `client_id` | `string` | 是 | 授权服务器分配的客户端标识<br>例：`"my-client"` |
| `authorization_endpoint` | `string` | 是 | 授权端点完整 URL |
| `token_endpoint` | `string` | 是 | token 端点完整 URL |
| `client_secret` | `string` | 否 | 机密客户端才需要；公开客户端留空走 PKCE |
| `scopes` | `array<string>` | 否 | 申请的 scope 列表 |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `authorization_url` | `string` | 否 | 带 code_challenge / state 的授权地址 |
| `access_token` | `string` | 否 | 换到的访问令牌 |
| `expires_at` | `float` | 否 | 过期时刻（epoch 秒）；None 表示不过期 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `OAUTH_ERROR` | 授权服务器拒绝（invalid_grant / invalid_client） | 用错误的 code 换 token |
| `OAUTH_ERROR` | token 已过期且没有 refresh_token | set_token 一个 expires_at=0 且无 refresh_token 的 token |
| `OAUTH_ERROR` | 缺少 code_verifier | 不先调 authorization_url() 直接 exchange |

相关：`mcp.client`、`mcp.initialize`

<a id="mcptoolscall"></a>

### MCP 调用工具

- 标识：`mcp.tools.call`
- 状态：**可用**

**是什么。** 按名字调用一个已暴露的工具，返回 content 文本数组与 isError 标志。

**解决什么。** 这里要能同时看清两类失败，所以面板刻意把它们显示成不同的错误码。JSON-RPC error（-32602，工具名不存在/参数结构非法）表示「这次调用本身不成立」，要改参数；result.isError=true 表示「调用成立、业务失败」，重发一次也不会好。混在一起的后果是客户端无法区分该重试还是该改参数——把 API 限流包成 JSON-RPC error，客户端会当成协议 bug。

**不做什么。** 不做进度通知（工具是短任务，没有进度可报）；不做 resumability（一次 tools/call 断了客户端重发即可，不需要按流补齐）；本项只做服务端（客户端单独成项：`mcp.client`）。

#### SDK 用法

```python
import asyncio

from apexpilot.agentkit.tool import register_tools, tool
from apexpilot.gateway.mcp import MCPServer
from apexpilot.kernel import SUPPORTED_ABI, AppContext, McpExposure, ModuleManifest, Settings


@tool(id="module:demo.echo", description="原样回显输入文本")
def echo(text: str) -> dict:
    """回显。

    Args:
        text: 要回显的文本
    """
    return {"echo": text}


ctx = AppContext(app_id="demo", settings=Settings(app_name="demo").validate())
register_tools(ctx.tool_registry, (echo,))
ctx.modules.register(
    ModuleManifest(
        id="demo",
        version="0.1.0",
        abi=f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}",
        mcp=McpExposure(tools=("echo",)),
    )
)
server = MCPServer(specs=(echo,), modules=ctx.modules, registry=ctx.tool_registry)


async def main() -> None:
    ok = await server.handle(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "module_demo__echo", "arguments": {"text": "hi"}},
        }
    )
    print(ok["result"]["isError"], ok["result"]["content"][0]["text"])  # False {"echo": "hi"}

    # 工具不存在：这是 JSON-RPC error，不是 isError
    bad = await server.handle(
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "nope"}}
    )
    print(bad["error"]["code"])  # -32602


asyncio.run(main())
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/mcp \
  -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -H 'accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"module_demo__echo","arguments":{"text":"hello"}}}'
# => {"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text",
#      "text":"{\"echo\": \"hello\"}"}],"isError":false}}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `name` | `string` | 是 | 工具名。用清单里的扁平名；这里也接受原始 id（手工调试不必先查映射）<br>例：`"module_demo__echo"` |
| `arguments` | `text` | 否 | 参数 JSON 对象文本。留空按无参调用（工具需要参数时会由工具自己报错）<br>例：`"{\"text\": \"hello\"}"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `content[].type` | `string` | 否 | 目前恒为 text |
| `content[].text` | `string` | 否 | 工具返回值的文本化形式；失败时是错误信息 |
| `isError` | `boolean` | 否 | true 表示调用成立但工具失败（不是 HTTP 错误，重试通常无意义） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `JSONRPC_-32602` | 未知工具 / 参数结构非法 | name 填 not-exist-tool |
| `tool_error` | 工具执行失败（result.isError=true） | 调用 module_demo__echo 但 arguments 里给错类型（text 传对象） |
| `invalid_arguments` | arguments 不是合法 JSON 对象 | arguments 填 {text: hello}（键没加引号，会被 YAML/JSON 拒） |
| `HTTP_401` | 未携带凭证 | 清掉登录态后运行 |

相关：`mcp.initialize`、`mcp.tools.list`

<a id="mcptoolslist"></a>

### MCP 工具清单

- 标识：`mcp.tools.list`
- 状态：**可用**

**是什么。** 返回当前对外暴露的工具清单，每项含扁平名、描述与 inputSchema。

**解决什么。** 清单**只含 manifest 里声明过的工具**（Q-11 默认不暴露）。默认不暴露而不是默认全开，因为可回收性不对称：漏列一个工具只需加一行，漏排一个敏感工具则是不可回收的数据事故——客户端可能已经调过了。面板逐个列出来，是为了能一眼核对「manifest 声明了几个」与「实际上去几个」；两者不等就是装配 bug，而这件事只有对着清单数才看得出来。

**不做什么。** 不做分页（几十个工具分页是无谓复杂度，nextCursor 一律不返回）；不发 list_changed 通知（清单装配后不变，要变更就显式 refresh()）；不返回原始 id 作为 name（对外统一扁平名，原始 id 只写在描述里便于溯源）。

#### SDK 用法

```python
import asyncio

from apexpilot.agentkit.tool import register_tools, tool
from apexpilot.gateway.mcp import MCPServer
from apexpilot.kernel import SUPPORTED_ABI, AppContext, McpExposure, ModuleManifest, Settings


@tool(id="module:demo.echo", description="原样回显输入文本")
def echo(text: str) -> dict:
    """回显。"""
    return {"echo": text}


ctx = AppContext(app_id="demo", settings=Settings(app_name="demo").validate())
register_tools(ctx.tool_registry, (echo,))
ctx.modules.register(
    ModuleManifest(
        id="demo",
        version="0.1.0",
        abi=f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}",
        mcp=McpExposure(tools=("echo",)),
    )
)
server = MCPServer(specs=(echo,), modules=ctx.modules, registry=ctx.tool_registry)


async def main() -> None:
    reply = await server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    for item in reply["result"]["tools"]:
        print(item["name"], item["inputSchema"]["properties"].keys())


asyncio.run(main())
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/mcp \
  -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -H 'accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'
# => {"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"module_demo__echo",
#      "description":"原样回显输入文本，用来验证 MCP 全链路",
#      "inputSchema":{"type":"object","properties":{"text":{...}},"required":["text"]}}, ...]}}
```

#### 输入

无输入参数。

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `tools[].name` | `string` | 否 | 扁平名：原始 id 里的 `:` 变 `_`、`.` 变 `__`（如 module:demo.echo → module_demo__echo），不含冒号与点号 |
| `tools[].description` | `string` | 否 | 工具描述；没写描述时给「<原始 id>（未提供描述）」，不返回空 |
| `tools[].inputSchema` | `object` | 否 | 由 Python 签名生成的 JSON Schema，可直接给模型做函数调用 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_401` | 未携带凭证 | 清掉登录态后运行 |
| `HTTP_406` | Accept 缺 text/event-stream | 用 curl 手调时漏掉 accept 头 |

相关：`mcp.initialize`、`mcp.tools.call`

<a id="mcpclient"></a>

### MCP 客户端（连别人的 MCP server）

- 标识：`mcp.client`
- 状态：**灰度**

**是什么。** 内置 MCP **客户端**：连上一个 MCP server，把它的工具包成 `ToolSpec` 交给 Agent 用。三种传输共用一份协议核心——stdio（起子进程）、Streamable HTTP（一个端点，响应可能是 JSON 也可能是 SSE）、旧版 HTTP+SSE（POST 只投递，结果从另一条长连接回来）。握手、请求按 id 关联、`tools/list` 自动翻页（nextCursor）、工具快照与 `refresh()`、`tools/call` 结果提取、超时与断链都在这一层。Q-27 上收的扩展面（`resources/list`、`resources/read`、`prompts/list`、`prompts/get`、`sampling/createMessage`）挂在同一个 `MCPClient` 上，单列在 `mcp.extensions` 能力里。

**解决什么。** 三种传输的**协议核心是同一份**，差别只在消息怎么进出。真正的坑全在传输上：Streamable HTTP 必须按 `content-type` 分派（server 可以一次回 JSON、也可以回 SSE 流）；旧版 SSE 的 POST 回的是空体，结果从长连接走；HTTP 会话靠 `Mcp-Session-Id` 头，而它只出现在 `initialize` 的响应里。这些各写一遍必然各错一遍，写对一次就够了。

**不做什么。** 不做 `roots`（告诉对方本机目录边界，属宿主文件系统策略，SDK 没有立场）；不做 `elicitation`（本批只支持 sampling 这一种 server → client 请求）；不做 OAuth 授权流程（鉴权头由宿主通过 `headers=` 给，换 token 由宿主负责）；三种传输都不重试（重试归上层，客户端自己重试会把一次失败在账本上变成多次）。

#### SDK 用法

```python
import asyncio

from apexpilot.agentkit import Agent, AgentLimits
from apexpilot.agentkit.mcp import (
    LegacySseTransport,
    MCPClient,
    StdioTransport,
    StreamableHttpTransport,
    mcp_tools,
)
from apexpilot.agentkit.message import Message


async def main() -> None:
    # 1) stdio：客户端起子进程（最常见的形态）
    transport = StdioTransport(["npx", "-y", "@modelcontextprotocol/server-filesystem", "/tmp"])
    client = MCPClient(transport, name="fs", timeout=30.0)

    async with client:
        print(client.server_info["name"], client.protocol_version)
        for tool in await client.list_tools():
            print(tool["name"], "-", tool.get("description", ""))

        # 工具 id 是 mcp:<server>.<tool>，模型看到的就是这个
        tools = await mcp_tools(client, only=["read_file", "list_directory"])
        print([spec.id for spec in tools])

        agent = Agent(
            name="fs-agent",
            instructions="用文件工具回答问题。",
            model=your_provider,          # 任意 ModelProvider
            tools=tools,
            limits=AgentLimits(max_steps=6),
        )
        print((await agent.run([Message.user("看下 /tmp 有什么")])).message.text)

    # 2) Streamable HTTP（单个端点，推荐）
    async with MCPClient(
        StreamableHttpTransport("https://mcp.example.com/mcp",
                                headers={"authorization": "Bearer xxx"}),
        name="remote",
    ) as remote:
        print(await remote.call_tool("search", {"q": "retention"}))

    # 3) 旧版 HTTP+SSE（老 server 只认这个）
    async with MCPClient(LegacySseTransport("https://old.example.com/sse"), name="legacy") as old:
        print(len(await old.list_tools()))


asyncio.run(main())
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/mcp/client/probe \
  -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"text":"你好 MCP"}'
# => {"transport":"stdio","server":"inline-echo","protocol_version":"2024-11-05",
#     "tools":["echo"],"input":"你好 MCP","output":"echo: 你好 MCP",
#     "note":"真跑：内联 stdio server 已完成 initialize + tools/list + tools/call"}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `text` | `string` | 否 | 传给内联 echo 工具的文本；留空按 hello<br>例：`"你好 MCP"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `transport` | `string` | 否 | 本次用的传输；探针固定 stdio（起子进程，不需要网络） |
| `server` | `string` | 否 | 对端 `serverInfo.name`，来自 `initialize` 的握手结果 |
| `protocol_version` | `string` | 否 | 协商出的协议版本（双方取各自支持的最高版） |
| `tools` | `array` | 否 | 远端工具名，来自 `tools/list` |
| `output` | `string` | 否 | 返回文本，来自 `tools/call`；探针里是内联 server 真产出的 `echo: <text>` |
| `note` | `string` | 否 | 明确说明这是真跑（不是装配自检） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `MCP_CONNECTION` | 起不来子进程 / 连不上端点 / 流中断 | 把 StdioTransport 的命令改成 not-exist-cmd |
| `MCP_TIMEOUT` | 握手或调用超时 | timeout 设成 0.1 后连一个慢 server |
| `MCP_PROTOCOL` | JSON-RPC 层面的错误（方法不存在、握手缺 tools 能力） | 对一个没声明 tools 能力的 server 调 list_tools |
| `MCP_TOOL` | 调用成立但工具业务失败（result.isError=true） | 调一个必然报错的远端工具 |

相关：`mcp.initialize`、`mcp.tools.list`、`mcp.tools.call`、`agentkit.agent-run`

<a id="mcpextensions"></a>

### MCP 扩展面（resources / prompts / sampling / 分页）

- 标识：`mcp.extensions`
- 状态：**灰度**

**是什么。** Q-27 上收的 MCP 客户端扩展面。`tools/list` 按 nextCursor 通用翻页（21 个工具每页 10 个能取全且无重复，游标回环直接抛错）、工具结果做快照并支持 refresh() 与 notifications/tools/list_changed 自动失效；新增 list_resources / read_resource / list_prompts / get_prompt，对端 capabilities 未声明时本地先拒、不发请求；sampling/createMessage 作为 server → client 的反向请求由 Sampler 处理。

**解决什么。** 早期版本只认「工具是最小可用面」，把 resources/prompts/sampling/分页全留给宿主，结果每个宿主各写一遍翻页和协议分派，各错各的。更关键的是 sampling 这类反向请求带 id，旧 _dispatch 用「有没有 id」区分请求与响应，会把 server 主动发来的请求当成不认识的响应丢掉，客户端与服务端各自等到超时——这个真 bug 是按「有没有 method」分类才修掉的。把扩展面收进 SDK，才能一次写对。

**不做什么。** 不做 roots（属宿主文件系统策略）；不做 elicitation（本批只支持 sampling）；不做 OAuth 授权流程；不做自动重试（归上层，客户端重试会把一次失败在账本上记成多次）；不把 resources/prompts 自动塞进模型上下文（取回来之后怎么用由宿主决定）。

#### SDK 用法

```python
from apexpilot.agentkit.mcp import (
    MCPClient, MCPProtocolError, SamplingRequest, SamplingResult,
)

# 扩展面挂在同一个 MCPClient 上，不是另起一个客户端：
names = ("list_resources", "read_resource", "list_prompts", "get_prompt")
print(all(hasattr(MCPClient, n) for n in names))
print(MCPProtocolError.__name__, SamplingRequest.__name__, SamplingResult.__name__)
```

#### HTTP 用法

```bash
# 没有独立 HTTP 端点：扩展面是 MCP 客户端协议层的方法，由宿主在自己的流程里调用。
# 试验台里 /mcp/client/probe 只演示 tools 链路；扩展面由 tester.commands 实跑单测验证。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `cursor` | `string \| null` | 否 | tools/list 分页游标；回环（同一 cursor 再次出现）必须报错而不是继续请求<br>例：`"page-2"` |
| `uri` | `string` | 否 | read_resource 的资源 URI<br>例：`"file:///tmp/report.md"` |
| `name` | `string` | 否 | get_prompt 的提示名<br>例：`"triage"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `tools` | `array<object>` | 否 | 跨页取全的工具清单，按 cursor 去重 |
| `resources / prompts` | `array<object>` | 否 | list 结果；能力未声明时本地先拒，不发请求 |
| `resource_content / prompt_messages` | `array<object>` | 否 | read / get 的返回内容 |
| `sampling_result` | `object` | 否 | Sampler 产出的 SamplingResult，回给发起请求的 server |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `MCP_CURSOR_LOOP` | 分页游标回环，抛 MCPProtocolError；不报错就会不停请求、白烧额度 | 跑 tests/test_mcp_extensions.py 的 cursor_loop 用例 |
| `MCP_CAPABILITY_MISSING` | 对端 capabilities 未声明 resources 或 prompts，本地先拒、不发请求 | 跑同一测试文件里 capability 未声明的用例 |
| `MCP_SERVER_REQUEST_DROPPED` | sampling 是 server → client 请求，必须按 method 分类；按 id 分类会丢包并两边超时 | 跑同一测试文件里的 sampling 用例（假 server 主动推请求） |

相关：`mcp.client`、`mcp.tools.list`、`mcp.tools.call`
