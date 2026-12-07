"""把 Agent 接进模型网关 —— 三种写法的对照，以及为什么档 2 是默认。

**它不是 SDK 的一部分**（和 ``deepseek.py`` 一样只放 examples）。区别在于它演示的
不是「怎么对接供应商」，而是「怎么让 agent 的每一次模型调用都经过准入与记账」。

问题长这样：

```text
ModelGateway.astream(principal, route, messages)   ← 需要「谁在调」和「调哪条路由」
Agent(model=...)              的 model 只有 astream(messages)
```

差的不是供应商适配，是把这两个上下文绑住。三条路，按推荐顺序：

===================================  ======  ========  ==========================
写法                                  代码量  事前拦截  什么时候用
===================================  ======  ========  ==========================
档 2 ``gw.provider_for(p, route)``      0 行      ✅      **默认**。SDK 已提供，
                                                          不缓存、不猜 principal
档 1 自己封 ``governed_agent()``        +4 行     ✅      想统一装配入口（多智能体
                                                          注册表、按请求建 agent）
档 0 鸭子类型 + ``SimpleNamespace``     8 行      ✅      不想继承 SDK 基类，且这个
                                                          对象不打算复用给 rerank
===================================  ======  ========  ==========================

三条都不能省掉的那件事：**principal 每个请求都不同，所以 provider（或 agent）必须
按请求绑**。下面 ``_dont_do_this()`` 演示了把它固化成单例会怎样。

跑一下::

    cd sdk && PYTHONPATH=apexpilot-framework/src .venv/bin/python \\
        examples/providers/gateway_provider.py
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any, AsyncIterator

from apexpilot.agentkit import Agent
from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import BaseModelProvider, ModelCapabilities, ModelChunk, Usage
from apexpilot.gateway.model import (
    GatewayProvider,
    MemoryQuotaLedger,
    ModelGateway,
    ModelRoute,
    QuotaLimit,
    StaticQuotaPolicy,
    grant_with,
)
from apexpilot.kernel.policy import Principal


class EchoProvider(BaseModelProvider):
    """最简 Impl Provider：只为把网关的记账跑出来。真供应商看 deepseek.py。"""

    def __init__(self, model_id: str, *, input_tokens: int = 10, output_tokens: int = 5) -> None:
        self._model_id = model_id
        self._usage = Usage(input_tokens=input_tokens, output_tokens=output_tokens)

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def capabilities(self) -> ModelCapabilities:
        # 如实声明：这个 Echo 不会真的调用工具，所以 supports_tools 保持 False。
        # 拍成 True 会让 Agent 传工具时一路放行到 provider 才失败。
        return ModelCapabilities(supports_streaming=True)

    async def _astream(
        self, messages: tuple[Message, ...], *, tools: tuple[Any, ...], **options: Any
    ) -> AsyncIterator[ModelChunk]:
        yield ModelChunk(
            delta_text=f"[{self._model_id}] 收到：{messages[-1].text}",
            usage=self._usage,
            finish_reason="stop",
        )


def build_gateway() -> tuple[ModelGateway, MemoryQuotaLedger]:
    ledger = MemoryQuotaLedger()
    gateway = ModelGateway(
        [
            ModelRoute("smart", EchoProvider("vendor/gpt-x")),
            ModelRoute(
                "premium",
                EchoProvider("vendor/gpt-4x", input_tokens=40, output_tokens=20),
                requires_scope="model:premium",
            ),
        ],
        quota_policy=StaticQuotaPolicy(
            grant_with(
                QuotaLimit("daily", 10_000, window_seconds=86_400),
                QuotaLimit("lifetime", 100_000),
            )
        ),
        ledger=ledger,
    )
    return gateway, ledger


def alice() -> Principal:
    """真实宿主里这个来自 ``auth.authenticate(request)``，不要在这里造。"""
    return Principal(subject_id="alice", tenant_id="acme", scopes=frozenset({"model:invoke"}))


# --------------------------------------------------------------------- 档 2


def tier2_sdk_provided(gateway: ModelGateway, principal: Principal) -> Agent:
    """推荐写法：一行，SDK 负责绑定、透传能力、显式关闭。

    对象里报的 ``model_id`` 是路由名而不是 ``vendor/gpt-x``——供应商名不外泄，
    与网关 ``_settle`` 记「调用方看到的名字」是同一口径。
    """
    return Agent(
        name="tier2",
        instructions="用一句话回答用户。",
        model=gateway.provider_for(principal, "smart"),
    )


# --------------------------------------------------------------------- 档 1


def governed_agent(gateway: ModelGateway, principal: Principal, /, **kwargs: Any) -> Agent:
    """档 1：把装配收成一个函数。

    好处是业务代码只写 ``governed_agent(gw, principal, name=..., instructions=...)``，
    「model 怎么来」在团队里只有一处答案。缺点是这段代码要自己维护。
    """
    route = kwargs.pop("route", "smart")
    return Agent(model=gateway.provider_for(principal, route), **kwargs)


# --------------------------------------------------------------------- 档 0


def tier0_duck_typed(gateway: ModelGateway, principal: Principal, route: str) -> Any:
    """档 0：不继承基类，凑出 Agent 真正用到的三个成员。

    依据：``Agent`` 全程只读 ``model_id`` / ``capabilities`` / ``astream``
    （``compress_history`` 也只调 ``astream``），而 ``ModelProvider`` 是
    ``runtime_checkable`` 的 Protocol，构造时不校验。

    **代价**：没有 ``ainvoke``，所以这个对象不能顺手给 ``LLMReranker`` 用
    （重排要 ``ainvoke``）。要复用就走档 2 / 档 1。
    """
    capabilities = gateway.route(route).provider.capabilities

    async def astream(
        messages: Any, *, tools: Any = (), **options: Any
    ) -> AsyncIterator[ModelChunk]:
        async for chunk in gateway.astream(principal, route, messages, tools=tools, **options):
            yield chunk

    return SimpleNamespace(model_id=route, capabilities=capabilities, astream=astream)


# --------------------------------------------------------------- 别这么做


def _dont_do_this(gateway: ModelGateway) -> Agent:
    """反例：把 principal 在应用启动时固化进单例。

    所有用户随后都记在 ``startup`` 这个身份上——配额形同虚设，而且从账本上看不出
    是谁花的。宿主每请求建一个 Agent（它只是 dataclass + 元组整理，很轻）即可。
    """
    startup_principal = Principal(subject_id="startup", scopes=frozenset({"model:invoke"}))
    return Agent(
        name="wrong", instructions="--", model=gateway.provider_for(startup_principal, "smart")
    )


# ------------------------------------------------------------------ 跑一下


async def demo() -> None:
    gateway, ledger = build_gateway()
    principal = alice()
    limit = QuotaLimit("daily", 10_000, window_seconds=86_400)

    print("档 2（SDK 提供）")
    agent = tier2_sdk_provided(gateway, principal)
    print("  model 是 GatewayProvider:", isinstance(agent.model, GatewayProvider))
    print("  对外 model_id =", agent.model.model_id, "（不是 vendor/gpt-x）")
    result = await agent.run([Message.user("你好")])
    print("  回答 =", result.message.text)
    print("  agent usage =", result.usage.total_tokens, "token")
    print("  账本 daily =", ledger.used("alice", limit, time.time()))

    print("档 1（自己封一层工厂）")
    result = await governed_agent(
        gateway, principal, name="t1", instructions="--"
    ).run([Message.user("再来一次")])
    print("  回答 =", result.message.text)

    print("档 0（鸭子类型，零继承）")
    duck = tier0_duck_typed(gateway, principal, "smart")
    text = "".join([chunk.delta_text async for chunk in duck.astream([Message.user("hi")])])
    print("  回答 =", text)
    print("  账本 daily =", ledger.used("alice", limit, time.time()))

    print("越权（premium 需要 model:premium）")
    from apexpilot.gateway.model import ModelScopeForbiddenError

    try:
        await governed_agent(
            gateway, principal, route="premium", name="t2", instructions="--"
        ).run([Message.user("hi")])
    except ModelScopeForbiddenError as error:
        print("  被拒 =", error)  # 原样冒到调用方：不是 ModelError，ReAct 不会当成可自愈

    print("反例（把 principal 固化成单例）")
    print("  单例 agent 的 principal =", _dont_do_this(gateway).model.principal.subject_id)
    print("  → 所有用户都会记到 startup 头上；这就是 provider 必须按请求绑的原因")


if __name__ == "__main__":
    asyncio.run(demo())
