"""``ModelProvider`` 视图：让 agent 循环也走网关的准入。

``ModelGateway`` 的签名是 ``astream(principal, model, messages)``——「谁在调」与
「调哪条路由」是调用方必须显式给的两个上下文；而 ``agentkit.Agent`` 持有的
``model`` 只有一个位置参数 ``astream(messages)``。两者相差的**不是**供应商适配，
而是把这两个上下文绑住。本模块只做这一件事。

它不含任何供应商 wire 格式、不做重试退避、不翻译异常——那三件分别是 Impl Provider、
``agentkit`` 的重放层、以及网关自己的事。

三条约束写死在这里，各对应一种「看着能用、实际在骗人」的接法：

1. ``model_id`` 报**路由名**而不是 ``provider.model_id``——与 ``_settle`` 里
   「账要按调用方看到的名字对」同一口径，也免得报错文案泄露供应商。
2. ``capabilities`` 原样**透传**被路由的 provider：网关自己从不声明能力。拍一个
   默认值（``ModelCapabilities()`` 的 ``supports_tools=False``）会让 Agent 一传工具
   就被 ``_check_capabilities`` 拦下，报一个与真实能力无关的错。
3. 准入异常**原样冒出去**：``QuotaExceededError`` / ``ModelScopeForbiddenError``
   不是 ``ModelError`` 子类。翻译成模型错误会让 ReAct 把它当成「可自愈」反复重试，
   而那正是配额被刷穿的方式。
"""

from __future__ import annotations

from contextlib import aclosing
from typing import TYPE_CHECKING, Any, AsyncIterator, Sequence

from ...agentkit.message import Message
from ...agentkit.model import BaseModelProvider, ModelCapabilities, ModelChunk
from ...kernel.policy import Principal

if TYPE_CHECKING:  # 只为类型标注；运行时单向依赖 service → provider，不成环
    from .service import ModelGateway

__all__ = ("GatewayProvider",)


class GatewayProvider(BaseModelProvider):
    """``(principal, route)`` 已绑定的模型视图，可直接交给 ``Agent(model=...)``。

    持有它等价于「以某个主体的身份、经某条路由调用模型」：每一次 ``astream`` 都会
    走一遍网关的准入（路由 → scope → 配额）与结算（账本 + 计量）。
    """

    def __init__(self, gateway: ModelGateway, principal: Principal, route: str) -> None:
        if not isinstance(principal, Principal):
            raise TypeError(
                f"principal 必须是 Principal，当前为 {type(principal).__name__}；"
                "匿名身份会让所有人共用一个配额桶"
            )
        if not isinstance(route, str) or not route.strip():
            raise ValueError("route 必须是非空字符串：报错文案与记账都按它归属")
        key = route.strip()
        # 装配期解析一次：路由名写错在这里就失败，而不是等到第一次调用模型——
        # 那时离出错的地方已经隔了一次用户请求。顺带拿到真实能力。
        found = gateway.route(key)
        self._gateway = gateway
        self._principal = principal
        self._route = key
        self._capabilities = found.provider.capabilities

    # ------------------------------------------------------------------ 描述
    @property
    def model_id(self) -> str:
        """路由名。**故意**不是 ``provider.model_id``。"""
        return self._route

    @property
    def capabilities(self) -> ModelCapabilities:
        """被路由 provider 的能力，原样透传。"""
        return self._capabilities

    @property
    def principal(self) -> Principal:
        """持有它的主体。不做成私有：排查「这段配额算谁的」时要能直接看。"""
        return self._principal

    # ------------------------------------------------------------------ 调用
    async def astream(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[Any] = (),
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        """覆盖基类：让「关闭」确定，不靠 GC。

        基类版本在 ``async for self._astream(...)`` 外面又包了一层生成器，而
        ``async for`` **不会**在调用方 ``aclose()`` 时自动关闭被迭代的子生成器
        ——结算会被拖到异步生成器 finalize。可「客户端断开就 aclose」恰恰是流式
        接口的常态，账本不能因此在一段时间里偏低。

        所以这里显式 ``aclosing``，并让 ``_astream`` 直接返回网关的流（零包装层）：
        一次 ``aclose`` 就能一路走到网关的 ``finally``。
        """
        normalized = self._normalize_messages(messages)
        self._check_capabilities(normalized, tools)
        async with aclosing(self._astream(normalized, tools=tuple(tools), **options)) as stream:
            async for chunk in stream:
                yield chunk

    def _astream(
        self,
        messages: tuple[Message, ...],
        *,
        tools: tuple[Any, ...],
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        """纯转发，**零包装层**：``aclose`` 要能直达网关的 ``finally``。

        片不改写——``usage`` 要落到网关的结算里。也不 try/except：准入失败与供应商
        失败都必须原样冒到调用方，包一层只会让「谁拒的、为什么拒」变得不可知。
        """
        return self._gateway.astream(self._principal, self._route, messages, tools=tools, **options)

    def __repr__(self) -> str:
        return f"GatewayProvider(route={self._route!r}, subject={self._principal.subject_id!r})"
