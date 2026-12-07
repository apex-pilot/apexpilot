"""``ModelGateway.provider_for`` 与 ``GatewayProvider`` 的契约。

这层存在的唯一理由：``Agent`` 只认 ``astream(messages, tools=...)``，而网关的准入
需要 ``(principal, route)`` 两个上下文。所以测试重点**不是**「转发有没有成功」，
而是四条不许退让的性质：

* 对外报的是**路由名**，不是供应商的 ``model_id``；
* ``capabilities`` 是**透传**的，不是拍的默认值；
* 额度**真扣**、计量真记，提前中断也算；
* 准入异常**原样**到调用方，不被 agent 或适配器吞掉。
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Optional, Sequence

import pytest

from apexpilot.agentkit import Agent, tool
from apexpilot.agentkit.message import Message, ToolCall
from apexpilot.agentkit.model import (
    BaseModelProvider,
    ModelCapabilities,
    ModelCapabilityError,
    ModelChunk,
    Usage,
)
from apexpilot.gateway.model import (
    GatewayProvider,
    MemoryQuotaLedger,
    ModelGateway,
    ModelRoute,
    ModelRouteNotFoundError,
    ModelScopeForbiddenError,
    QuotaExceededError,
    QuotaLimit,
    StaticQuotaPolicy,
    grant_with,
)
from apexpilot.kernel import Meter
from apexpilot.kernel.policy import Principal

DAILY = QuotaLimit("daily", 10_000, window_seconds=86_400)
NOW = 1_000.0

# ---------------------------------------------------------------------- 桩


class Stub(BaseModelProvider):
    """可编排的假 provider。

    ``model_id`` 故意与路由名不同：用来证明对外报的是路由名而不是供应商。
    ``script`` 按调用次数取分段——ReAct 需要「第一轮给工具调用、第二轮给结论」。
    """

    def __init__(
        self,
        *,
        caps: Optional[ModelCapabilities] = None,
        script: Optional[Sequence[Sequence[ModelChunk]]] = None,
        usage: Usage = Usage(input_tokens=10, output_tokens=5),
    ) -> None:
        self._caps = caps if caps is not None else ModelCapabilities(supports_streaming=True)
        self._script = (
            [list(part) for part in script]
            if script is not None
            else [[ModelChunk(delta_text="ok")]]
        )
        self._usage = usage
        self.calls = 0
        self.seen_tools: tuple[Any, ...] = ()

    @property
    def model_id(self) -> str:
        return "vendor:secret-model"

    @property
    def capabilities(self) -> ModelCapabilities:
        return self._caps

    async def _astream(
        self, messages: tuple[Message, ...], *, tools: tuple[Any, ...], **options: Any
    ) -> AsyncIterator[ModelChunk]:
        part = self._script[min(self.calls, len(self._script) - 1)]
        self.calls += 1
        self.seen_tools = tuple(tools)
        for chunk in part:
            # 每片都带 usage：真实供应商常边生成边报，且「提前中断」只有这种口径
            # 才可能知道已花掉多少
            yield ModelChunk(
                delta_text=chunk.delta_text,
                delta_tool_calls=chunk.delta_tool_calls,
                usage=self._usage,
                finish_reason=chunk.finish_reason,
            )


def who(
    subject: str = "alice",
    scopes: tuple[str, ...] = ("model:invoke",),
) -> Principal:
    return Principal(subject_id=subject, tenant_id="acme", scopes=frozenset(scopes))


def build(
    *,
    caps: Optional[ModelCapabilities] = None,
    script: Optional[Sequence[Sequence[ModelChunk]]] = None,
    requires_scope: Optional[str] = None,
    limit: int = 10_000,
    meter: Optional[Meter] = None,
) -> tuple[ModelGateway, Stub, MemoryQuotaLedger]:
    stub = Stub(caps=caps, script=script)
    route = ModelRoute(name="smart", provider=stub, requires_scope=requires_scope)
    ledger = MemoryQuotaLedger()
    policy = StaticQuotaPolicy(grant_with(QuotaLimit("daily", limit, window_seconds=86_400)))
    gw = ModelGateway([route], quota_policy=policy, ledger=ledger, meter=meter, clock=lambda: NOW)
    return gw, stub, ledger


HELLO = [Message.user("hi")]

# -------------------------------------------------------------------- 绑定


async def test_model_id_is_the_route_name_not_the_vendor() -> None:
    gw, _, _ = build()
    provider = gw.provider_for(who(), "smart")

    assert isinstance(provider, GatewayProvider)
    assert provider.model_id == "smart"  # 不是 vendor:secret-model
    assert provider.principal.subject_id == "alice"
    assert "smart" in repr(provider) and "secret" not in repr(provider)


async def test_unknown_route_fails_at_assembly_not_at_first_call() -> None:
    """路由名写错要在装配期炸：等到第一次调模型，离出错的地方已经隔了一次请求。"""
    gw, _, _ = build()
    with pytest.raises(ModelRouteNotFoundError):
        gw.provider_for(who(), "nope")


async def test_principal_is_required() -> None:
    gw, _, _ = build()
    with pytest.raises(TypeError, match="principal"):
        gw.provider_for(None, "smart")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="route"):
        gw.provider_for(who(), "  ")


# -------------------------------------------------------------------- 能力


async def test_capabilities_are_passed_through_not_defaulted() -> None:
    """透传的证明：底层说支持工具，Agent 传工具就能到 provider。"""
    gw, stub, _ = build(caps=ModelCapabilities(supports_tools=True, supports_streaming=True))
    provider = gw.provider_for(who(), "smart")

    assert provider.capabilities.supports_tools is True
    chunks = [chunk async for chunk in provider.astream(HELLO, tools=(object(),))]
    assert "".join(chunk.delta_text for chunk in chunks) == "ok"
    assert stub.seen_tools  # 工具真的透到了底层 provider


async def test_tools_rejected_when_provider_does_not_support_them() -> None:
    """没透传会变成什么：默认 ``supports_tools=False``，一传工具就报与真实能力无关的错。"""
    gw, stub, _ = build()  # 默认 capabilities(supports_streaming=True)
    provider = gw.provider_for(who(), "smart")

    with pytest.raises(ModelCapabilityError, match="工具"):
        [chunk async for chunk in provider.astream(HELLO, tools=(object(),))]
    assert stub.calls == 0  # 本地就能判的错不该打到供应商


# -------------------------------------------------------------------- 记账


async def test_streaming_through_gateway_settles_ledger_and_meter() -> None:
    meter = Meter(max_events=100)
    gw, _, ledger = build(meter=meter)
    provider = gw.provider_for(who(), "smart")

    chunks = [chunk async for chunk in provider.astream(HELLO)]
    assert "".join(chunk.delta_text for chunk in chunks) == "ok"
    assert ledger.used("alice", DAILY, NOW) == 15

    entries = meter.entries()
    assert len(entries) == 1
    assert entries[0].kind == "model"
    assert entries[0].name == "smart"  # 记路由名，不记供应商
    assert entries[0].total.total_tokens == 15


async def test_early_close_still_settles() -> None:
    """调用方只消费一片就关掉：已花掉的 token 仍要记账。"""
    gw, _, ledger = build(script=[[ModelChunk(delta_text="a"), ModelChunk(delta_text="b")]])
    provider = gw.provider_for(who(), "smart")

    stream = provider.astream(HELLO)
    assert (await stream.__anext__()).delta_text == "a"
    await stream.aclose()
    assert ledger.used("alice", DAILY, NOW) == 15


# -------------------------------------------------------------------- 准入


async def test_missing_scope_surfaces_and_provider_is_untouched() -> None:
    gw, stub, _ = build(requires_scope="model:premium")
    provider = gw.provider_for(who(scopes=("model:invoke",)), "smart")

    with pytest.raises(ModelScopeForbiddenError):
        [chunk async for chunk in provider.astream(HELLO)]
    assert stub.calls == 0


async def test_quota_exceeded_surfaces() -> None:
    gw, _, _ = build(limit=15)  # 一次调用正好用掉 15
    provider = gw.provider_for(who(), "smart")

    [chunk async for chunk in provider.astream(HELLO)]  # 已用 0 < 15 → 放行并结算 15
    with pytest.raises(QuotaExceededError):  # 已用 15 >= 15 → 拒
        [chunk async for chunk in provider.astream(HELLO)]


# ---------------------------------------------------------------- agent 端到端


async def test_agent_run_is_governed() -> None:
    """``Agent(model=gw.provider_for(...))``：调用方拿到的 usage 与账本必须一致。"""
    meter = Meter(max_events=100)
    gw, _, ledger = build(meter=meter)
    agent = Agent(name="q", instructions="简洁回答", model=gw.provider_for(who(), "smart"))

    result = await agent.run(HELLO)

    assert result.message.text == "ok"
    assert result.usage.total_tokens == 15
    assert ledger.used("alice", DAILY, NOW) == 15
    assert meter.entries()[0].name == "smart"


async def test_agent_tools_flow_through_the_gateway() -> None:
    """带工具的完整一轮：预检、两轮模型调用、工具执行、两轮结算都在治理下。"""

    @tool(id="builtin.add")
    def add(a: int, b: int) -> int:
        """两数相加。"""
        return a + b

    gw, stub, ledger = build(
        caps=ModelCapabilities(supports_tools=True, supports_streaming=True),
        script=[
            [
                ModelChunk(
                    delta_tool_calls=(
                        ToolCall(id="c1", name="builtin.add", arguments={"a": 1, "b": 2}),
                    ),
                    finish_reason="tool_calls",
                )
            ],
            [ModelChunk(delta_text="3", finish_reason="stop")],
        ],
    )
    agent = Agent(
        name="q", instructions="用工具算", model=gw.provider_for(who(), "smart"), tools=(add,)
    )

    result = await agent.run([Message.user("1+2 等于几")])

    assert result.message.text == "3"
    assert stub.calls == 2  # 一轮工具调用 + 一轮结论
    assert stub.seen_tools  # 工具 schema 经网关透到了 provider
    assert ledger.used("alice", DAILY, NOW) == 30  # 两轮各 15


async def test_agent_quota_exceeded_is_not_swallowed() -> None:
    """准入失败不是「工具失败」，不能被 ReAct 当成可自愈的错。"""
    gw, _, _ = build(limit=15)
    agent = Agent(name="q", instructions="简洁回答", model=gw.provider_for(who(), "smart"))

    await agent.run(HELLO)  # 首次放行并记账
    with pytest.raises(QuotaExceededError):
        await agent.run(HELLO)
