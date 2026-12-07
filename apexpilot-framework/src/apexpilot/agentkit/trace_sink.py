"""把引擎事件自动配对成 trace span。

## 为什么做成 EventSink 而不是改引擎

:mod:`apexpilot.agentkit.engine.events` 的契约写得很明确：**引擎只回答「发生了什么」，
不负责「存到哪、推给谁」**。所以「事件 → span」是一层观察者，不是引擎的职责。
把它做成 :class:`~apexpilot.agentkit.engine.events.EventSink` 的实现有三个好处：

1. 引擎一行不改，已有行为零风险；
2. 不注入时**零开销**（没有这层就是原来的路径）；
3. 可以和真正的存储 sink **串联**（:class:`TracingSink` 的 ``downstream``），
   既落库又出 span，不必写两份消费者。

## 配对的难点

``node_start`` / ``node_end`` 不是一对一：循环里同一节点会跑多轮，并发分支会交错。
所以配对键用 ``(node_id, step)`` 而不是 ``node_id``——只用后者时，循环第二轮的
``node_end`` 会关掉第一轮的 span，耗时统计整体错位。

子图入口有一对「只开不合实际执行」的 start/end（引擎用它告知「进了子图」），
这类也会被正常配对，不影响结果。**找不到配对的 end 一律忽略并计数**，
绝不抛异常——协议要求观察者的问题不能毁掉业务运行。
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

from ..kernel.trace import Span, Tracer
from .engine.events import (
    NODE_END,
    NODE_ERROR,
    NODE_START,
    RUN_END,
    RUN_START,
)

__all__ = ("TracingSink",)

logger = logging.getLogger(__name__)


class TracingSink:
    """``EventSink`` 实现：把 run / node 事件配对成 span。

    用法::

        tracer = Tracer(app_id="demo")
        sink = TracingSink(tracer)                  # 或 TradingSink(tracer, downstream=store)
        await engine.run(..., on_event=sink)
        for span in tracer.spans:                   # 跑完后拿到完整 span 树
            ...

    :param tracer: 目标 :class:`~apexpilot.kernel.trace.Tracer`。
    :param downstream: 可选的下游 sink（通常是落库/推送那一个）。本类会**先**处理事件
        再转发，且无论下游是否抛异常，span 都已收口。
    :param span_prefix: 节点 span 名前缀，默认 ``node``，最终形如 ``node:worker``。
    """

    __slots__ = ("_tracer", "_downstream", "_prefix", "_root", "_open", "_orphan", "_closed")

    def __init__(
        self,
        tracer: Tracer,
        downstream: Any = None,
        *,
        span_prefix: str = "node",
    ) -> None:
        self._tracer = tracer
        self._downstream = downstream
        self._prefix = span_prefix
        #: 当前 run 的根 span
        self._root: Span | None = None
        #: pairing key → 未结束的 span
        self._open: dict[tuple[str, int | None], Span] = {}
        self._orphan = 0
        self._closed = 0

    # ------------------------------------------------------------------ 观测
    @property
    def open_spans(self) -> int:
        """尚未配对的 span 数。正常结束时应为 0；不为 0 说明有事件没发出来。"""
        return len(self._open) + (1 if self._root is not None else 0)

    @property
    def orphan_ends(self) -> int:
        """找不到配对 start 的 end 事件数。子图与并发下正常，持续增长才要看。"""
        return self._orphan

    @property
    def closed_spans(self) -> int:
        return self._closed

    # ------------------------------------------------------------------ 协议
    def __call__(
        self,
        event_type: str,
        payload: Mapping[str, Any],
        checkpoint: Mapping[str, Any] | None = None,
    ) -> int:
        """接收事件。**本方法不得抛异常**（协议硬约束）。"""
        offset = -1
        try:
            self._apply(event_type, payload)
        except Exception as exc:  # noqa: BLE001 - 观察者不得影响业务
            logger.debug("TracingSink 处理 %s 失败: %s", event_type, exc)

        if self._downstream is not None:
            try:
                result = self._downstream(event_type, payload, checkpoint)
                if isinstance(result, int):
                    offset = result
            except Exception as exc:  # noqa: BLE001 - 下游的问题同样不能上抛
                logger.debug("TracingSink 下游处理 %s 失败: %s", event_type, exc)
        return offset

    # ------------------------------------------------------------------ 内部
    def _apply(self, event_type: str, payload: Mapping[str, Any]) -> None:
        if event_type == RUN_START:
            # 上一轮若没收口（异常退出），先关掉，避免 span 永久挂起
            self._close_root(status="error", error="被新的 run 覆盖（上一轮未正常结束）")
            self._root = self._tracer.start_span("run")
            return

        if event_type == RUN_END:
            self._close_root()
            return

        if event_type not in (NODE_START, NODE_END, NODE_ERROR):
            # 其余事件（fanout / interrupt / cancel / resume）暂不映射为 span：
            # 它们没有天然的开始-结束配对，硬套会造出一堆零长度 span。
            return

        node_id = str(payload.get("node_id") or "")
        if not node_id:
            return
        step = payload.get("step")
        key = (node_id, step if isinstance(step, int) else None)

        if event_type == NODE_START:
            name = f"{self._prefix}:{node_id}"
            self._open[key] = self._tracer.start_span(name, parent=self._root)
            return

        span = self._open.pop(key, None)
        if span is None:
            self._orphan += 1
            return

        if event_type == NODE_ERROR:
            raw_error = payload.get("error") or payload.get("message")
            self._tracer.end_span(span, status="error", error=str(raw_error or "node_error"))
        else:
            self._tracer.end_span(span, status="ok")
        self._closed += 1

    def _close_root(self, *, status: str = "ok", error: str | None = None) -> None:
        # 先关所有未配对的节点 span，再关根：否则导出的树里会出现「父已结束、
        # 子仍在跑」的非法状态，OTLP 消费方会当成数据错误
        for span in list(self._open.values()):
            try:
                self._tracer.end_span(span, status="error", error="父 run 结束时仍未收到 node_end")
                self._closed += 1
            except Exception:  # noqa: BLE001
                pass
        self._open.clear()
        if self._root is not None:
            self._tracer.end_span(self._root, status=status, error=error)
            self._closed += 1
            self._root = None

    def __repr__(self) -> str:
        return (
            f"TracingSink(open={self.open_spans}, closed={self._closed}, "
            f"orphan={self._orphan})"
        )
