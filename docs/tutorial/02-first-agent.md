# 02 第一个 agent

## 本章目标

让一个 agent 在进程里跑起来：它**自己决定**调用工具、拿到结果、再给出回答。

用假模型，不花钱、不联网。这一步验证的不是「模型聪明」，而是三件工程事实：

1. 循环能走（模型 → 工具 → 模型 → 结束）；
2. 工具能被真正调用，结果能回填；
3. 步数有上限，不会无限转。

**本章结束你有**：一个能调工具的 agent，以及一个第 4 章可以直接换成真模型的构造方式。

---

## 2.1 为什么先用假模型

真模型有三个问题，全都**干扰判断**：

| 问题 | 症状 |
|---|---|
| 花钱 | 每次调试都计费，逼你「一次写对」，反而更容易写错 |
| 不确定 | 同一个问题两次调用可能不同，出问题时不知道是自己错了还是模型变了 |
| 慢 | 一次往返几秒，改一行等十秒 |

而这一章要确认的事情（循环、工具、上限）和模型聪明不聪明**完全无关**。用一个按脚本走的
假模型，这三个问题同时消失，而且失败一定是你的代码有问题。

## 2.2 写第一个工具：查服务状态

建 `opspilot/tools/builtin.py`：

```python
"""OpsPilot 内置工具。

工具 id 的形状是硬要求：``<命名空间>.<名称>``。命名空间标来源——
``builtin.`` 内置、``module:`` 模块、``mcp:`` 来自外部 MCP server。
写错形状会在登记时被拒，不会静默生效。
"""

from __future__ import annotations

from typing import Any

from apexpilot.agentkit.tool import tool


@tool(id="module:ops.check_service")
def check_service(name: str) -> dict[str, Any]:
    """查一个服务的运行状态。

    Args:
        name: 服务名，如 api / worker / db
    """
    # 真实实现会去查 Prometheus 或 K8s；这一章先返回固定值，把链路跑通
    return {"name": name, "status": "running", "uptime_hours": 72}
```

三点值得注意：

- **docstring 就是给模型看的说明**。`Args:` 里每一项都会变成参数描述——模型靠它决定
  该传 `"api"` 还是 `"api 服务"`；
- **返回值必须是可序列化的 dict**，它会被转成文本回填给模型；
- 装饰之后 `check_service` **不再是普通函数**，而是一个 `ToolSpec`（见 2.5）。

## 2.3 写假模型：它在验证什么

建 `opspilot/providers.py`（第 4 章会替换掉这里的内容，但**不会改调用方**）：

```python
"""模型装配。

第 2 章：一个按脚本走的假模型，用来验证循环与工具调用。
第 4 章：换成真实供应商 + 网关，这里的 ScriptedProvider 保留给测试用。
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Sequence

from apexpilot.agentkit.model import (
    BaseModelProvider,
    ModelCapabilities,
    ModelChunk,
    ModelProvider,          # 只用来标类型
)
from apexpilot.agentkit.message import ToolCall


class ScriptedProvider(BaseModelProvider):
    """固定脚本：第一轮要求调工具，看到工具结果后收尾。

    刻意不做「理解用户意图」——那会把「循环对不对」和「模型行不行」两件事
    混在一起，出问题时无法二分定位。
    """

    @property
    def model_id(self) -> str:
        return "scripted:ops"

    @property
    def capabilities(self) -> ModelCapabilities:
        # 不声明 supports_tools 的话，Agent 不会把工具 schema 发过来，
        # 而假模型压根不需要 schema——但声明它才是真实形态
        return ModelCapabilities(supports_tools=True)

    async def _astream(
        self,
        messages: Sequence[Any],
        *,
        tools: Sequence[Any] = (),
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        # 判断「工具结果回来了没有」：有 role=tool 的消息就说明这一轮该收尾了
        answered = any(
            getattr(getattr(item, "role", None), "value", "") == "tool" for item in messages
        )
        if answered:
            yield ModelChunk(delta_text="api 服务在运行（已运行 72 小时）。", finish_reason="stop")
            return

        # 工具的**扁平名**：id 里的 : → _ 、. → __
        # module:ops.check_service  →  module_ops__check_service
        yield ModelChunk(
            delta_tool_calls=(
                ToolCall(id="call_1", name="module_ops__check_service", arguments={"name": "api"}),
            ),
            finish_reason="tool_calls",
        )
```

**扁平名是这里最容易错的地方**：模型 API 普遍不接受函数名里的 `:` 和 `.`，所以 id 会被
扁平化。假模型必须返回扁平名，否则会得到「工具不存在」——而这个错误看起来像「工具没注册」。

## 2.4 组装 agent

建 `opspilot/agents/triage.py`：

```python
"""分诊 agent：故障进来后第一个接手的那一个。

第 2 章它只会「查一个服务」；第 9 章会把它升级成 planner，分派给几个专职 agent。
"""

from __future__ import annotations

import asyncio

from apexpilot.agentkit import Agent, AgentLimits
from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import ModelProvider

from opspilot.providers import ScriptedProvider
from opspilot.tools.builtin import check_service


def build_triage_agent(model: ModelProvider) -> Agent:
    """只依赖 ``ModelProvider`` 接口——所以第 4 章换真模型时这里一行都不用改。"""
    return Agent(
        name="triage",
        instructions="你是运维助手。用户问服务状态时，先调用工具确认，再回答。",
        model=model,
        tools=(check_service,),
        limits=AgentLimits(max_steps=4),   # 上限：防止模型反复调同一个工具烧钱
    )


async def main() -> None:
    agent = build_triage_agent(ScriptedProvider())
    result = await agent.run([Message.user("api 服务还活着吗？")])
    print("回答：", result.message.text)
    print("步数：", result.steps)
    print("工具调用：", [(r.tool_call_id, r.ok) for r in result.tool_results])


if __name__ == "__main__":
    asyncio.run(main())
```

## 2.5 跑起来，然后读懂输出

```bash
./.venv/bin/python -m opspilot.agents.triage
```

```
回答： api 服务在运行（已运行 72 小时）。
步数： 2
工具调用： [('call_1', True)]
```

三个数字各有含义，别只看回答：

| 输出 | 说明什么 |
|---|---|
| `步数：2` | 模型被调了两次：第一次要工具，第二次收尾。如果这里是 1，说明工具没被调；如果是 4（等于 `max_steps`），说明它在打转 |
| `ok=True` | 工具**真的执行了**并且没抛异常。`ok=False` 时错误信息在 `result.error` 里，且它会被回填给模型 |
| `tool_call_id` | 模型给的那次调用的 id，和 `ToolCall.id` 对得上，对账用 |

**`ok=False` 不抛异常**，这是刻意的：工具失败是正常业务结果（服务名写错、接口超时），
模型拿到错误信息后通常能自我纠正。抛异常会让整条链断掉，用户只看到 500。

## 2.6 `ToolSpec` 的三种用法

装饰之后 `check_service` 不再是函数。按需要选：

```python
check_service.fn("api")                      # 直接调，绕过校验（业务代码里用）
await check_service.ainvoke({"name": "api"}) # 带校验，模型走的就是这条
print(check_service.schema())                # 给模型的工具描述长什么样
```

`ainvoke` 参数类型不对时**不抛异常**，返回 `ok=False` + 错误信息。模型给的参数不可信，
这一层必须挡住，不能让错误值跑到业务函数里。

## 2.7 现在你的项目能做什么

```bash
./.venv/bin/python -m opspilot.agents.triage
```

- agent 能自主调工具、拿结果、给出回答；
- 步数有上限，不会无限循环；
- 工具失败会回填给模型而不是炸链路；
- `build_triage_agent(model)` **只依赖接口**，换模型不动业务代码。

> 🧪 **可以点着看**：`cd workbench && npm run dev` → 「使用方案」→ **① 最小可用对话**

## 下一章

现在只有**一个自己写的**工具。真实运维场景里，你要接的是已有的东西：内部 HTTP 接口
（查发布记录）、别人的 MCP server（K8s / Prometheus）。下一章把三种工具来源都接上。
👉 [03 三种工具来源](03-tools.md)
