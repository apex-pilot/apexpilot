#!/usr/bin/env python3
"""G-SDK-3 冒烟：在只有安装产物的环境里跑通「建应用 → 一次对话 → 一次工具调用」。

这个脚本刻意不碰仓库里的测试辅助、也不把 `src` 塞进 `sys.path` —— 它检验的正是
「装出来的包能不能用」。在源码目录里 pytest 全绿不算数：打包配置漏掉子包、入口模块
没被带上、`py.typed` 缺失，只有换一个目录、换一个解释器执行它才会暴露。

用法（在目标环境里，从任意目录执行）：

    /path/to/venv/bin/python scripts/smoke_install.py

退出码 0 表示通过；非 0 时逐条打印失败原因，便于直接对着改。
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any, AsyncIterator, Sequence

from apexpilot import __version__
from apexpilot.agentkit import (
    Agent,
    AgentLimits,
    BaseModelProvider,
    Message,
    ModelCapabilities,
    ModelChunk,
    ToolCall,
    register_tools,
    tool,
)
from apexpilot.kernel import SUPPORTED_ABI, Settings, create_app

#: 工具 id 必须带命名空间（`<模块>:<工具>`），扁平名由框架派生。
TOOL_ID = "module:smoke.echo"
FLAT_NAME = "module_smoke__echo"


@tool(id=TOOL_ID)
def echo(text: str) -> dict[str, Any]:
    """原样回显输入。"""
    return {"echo": text}


class ScriptedProvider(BaseModelProvider):
    """固定脚本的假模型：第一轮要求调工具，看到工具结果后收尾。

    不连真实供应商 —— 冒烟要验证的是「装好的包装配起来能不能跑」，
    不是供应商网络通不通，后者会把无关故障混进来。
    """

    @property
    def model_id(self) -> str:
        return "smoke:scripted"

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities(supports_tools=True)

    async def _astream(
        self,
        messages: Sequence[Any],
        *,
        tools: Sequence[Any] = (),
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        seen_tool_result = any(
            getattr(getattr(message, "role", None), "value", "") == "tool" for message in messages
        )
        if seen_tool_result:
            yield ModelChunk(delta_text="回显完成。", finish_reason="stop")
            return
        yield ModelChunk(
            delta_tool_calls=(ToolCall(id="c1", name=FLAT_NAME, arguments={"text": "hello"}),),
            finish_reason="tool_calls",
        )


async def run_smoke() -> list[str]:
    """跑一遍完整链路，返回问题清单（空列表=通过）。"""
    problems: list[str] = []

    app = create_app(Settings(app_name="smoke", env="test"))
    app.startup()
    register_tools(app.ctx.tool_registry, [echo])

    if not app.ctx.tool_registry.has(TOOL_ID):
        problems.append("工具没有登记进注册表")

    agent = Agent(
        name="smoke",
        instructions="你是冒烟测试助手，需要信息时调用工具。",
        model=ScriptedProvider(),
        tools=(echo,),
        limits=AgentLimits(max_steps=4),
    )
    result = await agent.run([Message.user("echo hello")])

    if not result.message.text:
        problems.append("最终消息为空")
    if len(result.tool_results) != 1:
        problems.append(f"工具调用次数应为 1，实际 {len(result.tool_results)}")
    else:
        only = result.tool_results[0]
        if not only.ok:
            problems.append(f"工具执行失败：{only.error}")
        elif only.value != {"echo": "hello"}:
            problems.append(f"工具返回值不对：{only.value!r}")

    app.shutdown()
    return problems


def main() -> int:
    major, minor = SUPPORTED_ABI
    print(f"apexpilot {__version__}，宿主 ABI {major}.{minor}")

    problems = asyncio.run(run_smoke())
    if problems:
        for problem in problems:
            print(f"✗ {problem}")
        return 1

    print("✓ 建应用 + 一次对话 + 一次工具调用，全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
