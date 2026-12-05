"""在**真实模型**上验收 ``agent-run``。

三个假 Provider 只能证明「我们以为的协议形态能跑通」，证明不了「真模型的形态我们
认得」。这个脚本用 DeepSeek 真机跑一次完整 ReAct：模型必须调两个工具、拿到结果、
再给结论。

用法::

    export DEEPSEEK_API_KEY=sk-...
    sdk/.venv/bin/python -m examples.verify_agent_run

退出码：0 链路成立；1 某一环断了（脚本会指出断在哪）；2 缺配置。
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from datetime import datetime, timezone

from examples.providers.deepseek import DeepSeekProvider

from apexpilot.agentkit import Agent, AgentLimits, Message, tool

#: 工具真的被调用过的痕迹。断言要看这个，而不是只看模型最终说了什么——
#: 模型完全可能不调工具、凭记忆编一个时间出来，然后回答得很像样。
TOOL_LOG: list[str] = []


@tool(id="module:demo.clock")
def clock() -> dict[str, str]:
    """返回当前 UTC 时间（ISO 8601）。"""
    TOOL_LOG.append("clock")
    return {"utc": datetime.now(timezone.utc).isoformat(timespec="seconds")}


@tool(id="module:demo.lookup")
def lookup(topic: str) -> dict[str, str]:
    """查一条内部手册。合法 topic：deploy（发布节奏）、rollback（回滚步骤）。"""
    TOOL_LOG.append(f"lookup:{topic}")
    manual = {
        "deploy": "灰度 10% → 观察 30 分钟 → 全量",
        "rollback": "先回滚镜像，再核对迁移脚本",
    }
    return {"topic": topic, "text": manual.get(topic, "无此条目")}


PROMPT = (
    "先调用 demo.clock 拿到当前 UTC 时间，再调用 demo.lookup 查 deploy 的发布节奏，"
    "最后用一句话把「具体时间 + 发布节奏」合起来回答，不要省略时间。"
)


async def main() -> int:
    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        print("缺少环境变量 DEEPSEEK_API_KEY", file=sys.stderr)
        return 2

    provider = DeepSeekProvider(
        api_key=api_key,
        model=os.environ.get("DEEPSEEK_MODEL", "deepseek-flash"),
    )
    agent = Agent(
        name="verify",
        instructions="你是运维助手。需要事实时必须调用工具，不要凭记忆编造时间或流程。",
        model=provider,
        tools=(clock, lookup),
        limits=AgentLimits(max_steps=6),
    )

    started = time.perf_counter()
    result = await asyncio.wait_for(agent.run([Message.user(PROMPT)]), timeout=240)
    elapsed = time.perf_counter() - started

    answer = (result.message.text if result.message else "") or ""
    print(f"model       : {provider.model_id}")
    print(f"steps       : {getattr(result, 'steps', '?')}")
    print(f"工具调用    : {' → '.join(TOOL_LOG) or '（无）'}")
    print(f"最终回答    : {answer.strip()}")
    print(f"耗时        : {elapsed:.1f}s")

    breaks: list[str] = []
    if not answer.strip():
        breaks.append("最终回答为空（模型没收敛出文本）")
    if "clock" not in TOOL_LOG:
        breaks.append("模型没有调用 demo.clock")
    if not any(entry.startswith("lookup:") for entry in TOOL_LOG):
        breaks.append("模型没有调用 demo.lookup")

    if breaks:
        for item in breaks:
            print(f"✗ {item}")
        return 1

    print("✓ 真机 ReAct 链路成立：模型调了工具、拿到结果、给出了含事实的结论")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
