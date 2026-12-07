# 03 三种工具来源

## 本章目标

把 OpsPilot 能用的工具从一种扩到三种：

| 来源 | 什么时候用 | 用什么 |
|---|---|---|
| 自己写 | 逻辑在我们进程里（读配置、算聚合） | `@tool` |
| 已有 HTTP 接口 | 内部系统已经提供了 REST（发布记录、CMDB） | `ToolBridge` |
| 别人的 MCP server | 对方只提供 MCP（K8s、Prometheus、日志平台） | `MCPClient` |

三者最后都变成 `ToolSpec`，**对 Agent 完全一样**——这是关键，不然每接一个来源就要改一次
agent。

**本章结束你有**：三类工具同时挂在一个 agent 上。

---

## 3.1 自己写：已经会了

第 2 章的 `check_service` 就是这类。补一句判断标准：**逻辑在我们进程里、不需要跨服务**，
就自己写。跨服务的（查发布记录、查 CMDB）不要自己写——那就是在写一个没人维护的 HTTP 客户端。

## 3.2 已有 HTTP 接口：`ToolBridge`

内部发布系统有个接口 `GET https://deploy.internal/api/services/{service}/releases/latest`，
返回 `{"release": {"version": "1.4.2", "at": "..."}}`。

建 `opspilot/tools/bridge.py`：

```python
"""把内部 HTTP 接口变成工具。

为什么不直接写个函数发请求：手写版会漏掉四件事——主机白名单、凭证注入、超时与重试、
响应裁剪。这四件每接一个接口就要重写一遍，而漏掉任何一件的后果都不小：
白名单漏了会被模型诱导去打内网任意地址，凭证塞进 header 以外的位置会进日志。
"""

from __future__ import annotations

import os

from apexpilot.gateway.tool_bridge import (
    BridgePolicy,
    HttpToolSpec,
    StaticCredentials,
    ToolBridge,
)


def build_bridge() -> ToolBridge:
    bridge = ToolBridge(
        # 白名单是安全边界：allowed_hosts 留空 = **全部拒绝**，不是全部允许
        policy=BridgePolicy(
            allowed_hosts=("deploy.internal",),
            allowed_methods=("GET",),
            max_timeout=5.0,
            max_retries=1,
        ),
        # 凭证走这里，**不要**塞进 spec.headers —— head 里的东西会进日志与 trace
        credentials=StaticCredentials(
            headers={"x-api-key": os.environ.get("DEPLOY_API_KEY", "dev-no-key")}
        ),
    )

    bridge.register(
        HttpToolSpec(
            tool_id="deploy.last_release",
            method="GET",
            # {service} 是路径参数：从模板自动解析，不用手写 path_params
            url="https://deploy.internal/api/services/{service}/releases/latest",
            description="查一个服务最近一次发布的版本与时间",
            parameters={"service": {"type": "string", "description": "服务名，如 api"}},
            required=("service",),
            # 只把 release 子树交给模型：整个响应体可能几百 token，而模型只需要三个字段
            response_path="release",
        )
    )
    return bridge
```

四个设计点，每个都对应一类线上事故：

| 机制 | 不做会怎样 |
|---|---|
| `allowed_hosts` 白名单 | 模型被诱导把 `service` 填成 `../../admin` 或换主机，打到内网任意地址 |
| `required` + `parameters` | 模型不知道要传什么，反复试错 |
| `response_path` | 几百 token 的响应全进上下文，挤掉真正有用的历史 |
| 注册期校验 | 策略不允许的接口**注册时就失败**，不是等第一次调用才发现 |

**凭证为什么不能放 `spec.headers`**：那是给静态头（`accept`、`x-tenant`）用的，会跟着
spec 进日志、进 trace、进错误信息。凭证走 `CredentialProvider`，只在发请求那一刻被取用。
多租户场景换成「按调用方查库」的实现即可，接口不变。

## 3.3 别人的 MCP server：`MCPClient`

K8s 有个现成的 MCP server，我们不想重写它。

建 `opspilot/tools/mcp.py`：

```python
"""连外部 MCP server，把它的工具包成 ToolSpec。

传输选哪个只看对端：
- 本地命令行工具 → StdioTransport（客户端起子进程）
- 远程单端点 → StreamableHttpTransport（新规范，优先）
- 老 server 只认旧规范 → LegacySseTransport
"""

from __future__ import annotations

from apexpilot.agentkit.mcp import (
    MCPClient,
    StdioTransport,
    StreamableHttpTransport,
    mcp_tools,
)


async def open_k8s_tools() -> tuple[MCPClient, tuple]:
    """连 K8s MCP server，只取诊断相关的三个工具。

    **only= 白名单应该默认传**：远端 server 动辄暴露几十个工具，全塞给模型会让
    工具选择变差，也会把不该给的写操作（删 pod）递到模型手上。
    """
    client = MCPClient(
        StreamableHttpTransport(
            "https://mcp.internal/k8s",
            headers={"authorization": "Bearer " + token()},   # 鉴权头由你给
        ),
        name="k8s",
        timeout=15.0,
    )
    await client.start()
    tools = await mcp_tools(client, only=["get_pods", "describe_pod", "get_events"])
    return client, tools
```

工具 id 是 `mcp:k8s.get_pods` —— `name=` 就是那个命名空间，它同时是权限边界：
两个 server 有同名工具不会撞车，日志里也能看出调用打到了谁身上。

`mcp_tools` **只取一次工具清单**（工具快照）。别每轮都调：工具集在运行期基本不变，
每轮重取会让「模型看到的工具」随会话漂移，属于最难查的那类问题。

一句话记住三种传输的区别：

```python
StdioTransport(["npx", "-y", "@modelcontextprotocol/server-filesystem", "/tmp"])
StreamableHttpTransport("https://mcp.internal/k8s", headers={...})   # 一个端点，响应可能是 JSON 也可能是 SSE
LegacySseTransport("https://old.internal/sse")                       # POST 只投递，结果从长连接回
```

协议的差异（`content-type` 分派、`Mcp-Session-Id` 会话头、旧规范的相对路径 endpoint）
都在传输层处理掉了，**换传输不用改调用代码**。

## 3.4 三类工具合到一起

```python
# opspilot/agents/triage.py —— 只改 tools 这一行
from opspilot.tools.bridge import build_bridge
from opspilot.tools.mcp import open_k8s_tools


async def build_with_all_tools(model) -> tuple[Agent, MCPClient]:
    bridge = build_bridge()
    mcp_client, k8s_tools = await open_k8s_tools()

    agent = Agent(
        name="triage",
        instructions="你是运维助手。查状态用 check_service，查发布用 deploy.last_release，查集群用 mcp:k8s.*。",
        model=model,
        tools=(
            check_service,              # 自己写的
            *bridge.to_tool_specs(),    # HTTP 接口
            *k8s_tools,                 # 外部 MCP
        ),
        limits=AgentLimits(max_steps=6),
    )
    return agent, mcp_client      # 客户端要返回给调用方负责关闭
```

`to_tool_specs()` 出来的是标准 `ToolSpec`，和 `@tool` 装饰出来的一模一样——所以
Agent 不需要知道工具从哪来。

> **记得关 MCP 客户端**。它可能持有子进程或长连接。用 `async with MCPClient(...)` 或者
> 在请求结束时 `await client.close()`，否则第 11 章做定时巡检时会攒出一堆僵死进程。

## 3.5 验证：桥和 MCP 都真的通了

```python
import asyncio

from opspilot.tools.bridge import build_bridge


async def main() -> None:
    bridge = build_bridge()
    # 这里换成你的桩地址；下面的输出假设桩返回 {"release": {"version": "1.4.2", "hours_ago": 6}}
    data = await bridge.ainvoke("deploy.last_release", {"service": "api"})
    print(data)      # {'version': '1.4.2', 'hours_ago': 6}  ← 外层 release 已被裁掉


asyncio.run(main())
```

看到的是 `release` **里面**的内容而不是整个响应体，说明 `response_path` 生效了。

MCP 那侧的自检：

```python
client, tools = await open_k8s_tools()
print([t.id for t in tools])     # ['mcp:k8s.get_pods', 'mcp:k8s.describe_pod', ...]
```

## 3.6 现在你的项目能做什么

- 三类工具挂在同一个 agent 上，模型不区分来源；
- HTTP 桥有主机白名单、凭证注入、超时重试、响应裁剪，都在一处；
- MCP 三传输可换，工具白名单可控；
- MCP 客户端的生命周期有明确归属（由调用方关闭）。

> 🧪 **可以点着看**：`cd workbench && npm run dev` → 「使用方案」→ **② 工具调用与审批中断**

## 下一章

工具齐了，但模型还是假的——它不会真的理解「api 服务挂了要不要紧」。下一章换成真供应商，
并且**从第一次真实调用起就带着身份和额度**，不然等上线才发现配额根本没生效。
👉 [04 接真模型](04-models.md)
