"""进程内沙箱：默认实现，只用标准库。

它**不防恶意代码**，只防「写错的代码拖垮进程」：无上限的并发、跑不完的循环、
一个把内存吐满的返回值。名字叫沙箱容易让人误会，所以 capabilities() 的 notes 里
写得很直白——骗过一次，下次就没人信这条通道了。
"""

from __future__ import annotations

import asyncio
from typing import Any, Mapping

from ..tool import ToolResult, ToolSpec
from .protocol import Enforced, IsolationLevel, Limits, encoded_size

__all__ = ("InProcessSandbox",)


class InProcessSandbox:
    """同进程执行，只加并发与输出两道闸。

    :param max_concurrency: 同时在跑的工具数上限。超出的**排队**而不是拒绝——
        拒绝会把「稍微忙一点」变成业务失败，而排队只慢不坏。
    :param limits: 默认限额，可在单次 ``execute`` 时覆盖。
    """

    __slots__ = ("_limits", "_max_concurrency", "_slots")

    name = "inprocess"

    def __init__(self, *, max_concurrency: int = 4, limits: Limits | None = None) -> None:
        if max_concurrency < 1:
            raise ValueError(f"max_concurrency 至少为 1，当前 {max_concurrency}")
        self._max_concurrency = max_concurrency
        self._limits = limits or Limits()
        # Semaphore 在 3.11 里不再绑定构造时的循环，可以放在 __init__
        self._slots = asyncio.Semaphore(max_concurrency)

    def capabilities(self) -> Enforced:
        return Enforced(
            isolation=IsolationLevel.INPROCESS,
            wall_seconds=True,
            max_output_bytes=True,
            notes=(
                "同进程执行：不防恶意代码，不隔离网络与文件系统",
                "并发上限 %d（排队，不拒绝）" % self._max_concurrency,
            ),
        )

    async def execute(
        self,
        spec: ToolSpec,
        arguments: Mapping[str, Any],
        *,
        limits: Limits | None = None,
        tool_call_id: str | None = None,
    ) -> ToolResult:
        effective = limits or self._limits

        async with self._slots:
            # 参数校验仍然只在 spec.ainvoke 里做一次（判断点 4）：沙箱管「在哪跑」，
            # 不管「参数对不对」。两边都校验迟早出现两套结论不一致。
            if effective.wall_seconds is None:
                result = await spec.ainvoke(arguments, tool_call_id=tool_call_id)
            else:
                try:
                    result = await asyncio.wait_for(
                        spec.ainvoke(arguments, tool_call_id=tool_call_id),
                        timeout=effective.wall_seconds,
                    )
                except (TimeoutError, asyncio.TimeoutError):
                    return ToolResult(
                        ok=False,
                        error=f"沙箱超时：{effective.wall_seconds}s 内未完成",
                        arguments=dict(arguments),
                        tool_call_id=tool_call_id,
                    )

        if not result.ok:
            return result

        size = encoded_size(result.value)
        if size > effective.max_output_bytes:
            # 拒绝而不截断（判断点 3）：截断后的 JSON 是坏数据，但它看起来像正常结果，
            # 下游会得到「成功但内容不对」，这是最难排查的一类故障。
            return ToolResult(
                ok=False,
                error=(
                    f"工具 {spec.id} 的输出 {size} 字节，超过上限 "
                    f"{effective.max_output_bytes} 字节（拒绝而不截断）"
                ),
                arguments=dict(result.arguments),
                tool_call_id=tool_call_id,
            )
        return result
