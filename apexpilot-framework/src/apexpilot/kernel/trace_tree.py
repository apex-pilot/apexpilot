"""执行轨迹树：按 trace_id 组织的 span 集合与聚合视图。

## 与同目录 ``trace.py`` 的分工

``trace.py`` 是**采集原语**：``Tracer`` 用 ContextVar 维护活动 span 栈，``SpanExporter``
协议把 span 交给 adapters（OTLP / 日志 / 文件），偏「边跑边送出去」。

本模块是**内存里的树**：span 按 ``trace_id`` 落成可查询的层级结构，提供
「一次执行里各阶段花了多少时间 / token / 钱、哪个阶段报错」这类汇总，偏
「跑完之后回看」。两者不互相替代——前者要低开销、可采样，后者要完整、可聚合。

## 为什么 trace_id 由调用方决定

一个执行可能横跨 Chat 轮次、Agent spawn、工具调用、沙箱操作。若每层都自己
``uuid4()``，同一次执行会被拆成互不相关的多棵树，看板上只剩碎片。所以
``start_span`` 接受显式 ``trace_id`` / ``parent_span_id``——由最外层执行决定根，
往下逐层传递（通常是 ``execution_id``）。

## 边界

- 只在内存：长期留存、跨进程查询、按时间范围检索属于宿主（要落库、要索引）；
- 不做采样：采样是部署决策，且会让「出事的那次恰好没采」；
- 不做导出：导出走 ``trace.py`` 的 ``SpanExporter``。
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional

from .execution import ErrorInfo, now_ms

__all__ = (
    "ExecutionSpan",
    "TraceManager",
    "trace_span",
)


@dataclass
class ExecutionSpan:
    """一次执行中的单个阶段。

    时间用**毫秒浮点**（``start_ms`` / ``end_ms``），不是 ``time.time()`` 秒：
    一次 Chat 轮次里工具调用常在几十毫秒级，秒级精度下它们全是 ``0.000``，
    汇总出来看不出瓶颈在哪。
    """

    name: str
    trace_id: str = ""
    span_id: str = ""
    parent_span_id: str = ""
    execution_id: str = ""
    start_ms: float = 0.0
    end_ms: float = 0.0
    status: str = "ok"
    error: Optional[ErrorInfo] = None
    tokens: int = 0
    cost: float = 0.0
    tags: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.span_id:
            self.span_id = uuid.uuid4().hex[:16]
        if not self.trace_id:
            self.trace_id = uuid.uuid4().hex[:16]
        if not self.start_ms:
            self.start_ms = now_ms()

    def finish(self, status: str = "ok", error: Optional[ErrorInfo] = None) -> None:
        self.end_ms = now_ms()
        self.status = status
        self.error = error

    @property
    def duration_ms(self) -> float:
        """耗时（毫秒）；未结束时按「到现在为止」计算。"""
        if self.end_ms:
            return round(self.end_ms - self.start_ms, 3)
        return round(now_ms() - self.start_ms, 3)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "execution_id": self.execution_id,
            "start_ms": round(self.start_ms, 3),
            "end_ms": round(self.end_ms, 3) if self.end_ms else None,
            "duration_ms": self.duration_ms,
            "status": self.status,
            "error": self.error.to_dict() if self.error else None,
            "tokens": self.tokens,
            "cost": self.cost,
            "tags": self.tags,
        }

    def __repr__(self) -> str:
        return (
            f"ExecutionSpan(name={self.name!r}, status={self.status!r}, "
            f"duration_ms={self.duration_ms})"
        )


class TraceManager:
    """按 ``trace_id`` 分组的内存 span 表。

    ``max_spans`` 是**单条 trace** 的上限而不是全局上限：一次长跑执行里某个循环
    打了上万次 span，淘汰策略必须保住「整条 trace 都在」或「整条都不在」，否则
    树会缺中间节点、父子关系断裂，比没有还难读。
    """

    __slots__ = ("_spans", "_max_spans")

    def __init__(self, max_spans: int = 20000) -> None:
        self._spans: Dict[str, List[ExecutionSpan]] = {}
        self._max_spans = max(1, int(max_spans))

    def start_span(
        self,
        name: str,
        *,
        trace_id: str = "",
        parent_span_id: str = "",
        execution_id: str = "",
        tags: Optional[dict] = None,
    ) -> ExecutionSpan:
        span = ExecutionSpan(
            name=name,
            trace_id=trace_id,
            parent_span_id=parent_span_id,
            execution_id=execution_id,
            tags=dict(tags or {}),
        )
        bucket = self._spans.setdefault(span.trace_id, [])
        bucket.append(span)
        if len(bucket) > self._max_spans:
            self._spans[span.trace_id] = bucket[-self._max_spans :]
        return span

    def finish_span(
        self,
        span: ExecutionSpan,
        status: str = "ok",
        error: Optional[ErrorInfo] = None,
    ) -> None:
        span.finish(status=status, error=error)

    def get_trace(self, trace_id: str) -> List[Dict[str, Any]]:
        """某个 trace 的全部 span（平铺，按开始顺序）。"""
        return [s.to_dict() for s in self._spans.get(trace_id, [])]

    def get_trace_tree(self, trace_id: str) -> Dict[str, Any]:
        """某个 trace 的树形视图（根 span 嵌套 children）。"""
        spans = self._spans.get(trace_id, [])
        children: Dict[str, List[ExecutionSpan]] = {}
        roots: List[ExecutionSpan] = []
        for s in spans:
            if s.parent_span_id:
                children.setdefault(s.parent_span_id, []).append(s)
            else:
                roots.append(s)

        def build(span: ExecutionSpan) -> Dict[str, Any]:
            node = span.to_dict()
            node["children"] = [build(c) for c in children.get(span.span_id, [])]
            return node

        return {"trace_id": trace_id, "spans": [build(r) for r in roots]}

    def summary(self, trace_id: str) -> Dict[str, Any]:
        """聚合：span 数、总耗时、总 token、总成本、错误数。"""
        spans = self._spans.get(trace_id, [])
        return {
            "trace_id": trace_id,
            "span_count": len(spans),
            "total_duration_ms": round(sum(s.duration_ms for s in spans), 3),
            "total_tokens": sum(s.tokens for s in spans),
            "total_cost": round(sum(s.cost for s in spans), 6),
            "error_count": sum(1 for s in spans if s.status == "error"),
        }

    def clear(self) -> None:
        self._spans.clear()

    def __repr__(self) -> str:
        return f"TraceManager(traces={len(self._spans)})"


@contextmanager
def trace_span(
    manager: TraceManager,
    name: str,
    *,
    trace_id: str = "",
    parent_span_id: str = "",
    execution_id: str = "",
    tags: Optional[dict] = None,
) -> Iterator[ExecutionSpan]:
    """上下文管理器：进块开 span，出块自动 finish（异常时记 ``error`` 并重抛）。"""
    span = manager.start_span(
        name,
        trace_id=trace_id,
        parent_span_id=parent_span_id,
        execution_id=execution_id,
        tags=tags,
    )
    try:
        yield span
    except Exception as e:
        manager.finish_span(
            span, status="error", error=ErrorInfo.from_exception(e, trace_id=span.trace_id)
        )
        raise
    else:
        manager.finish_span(span)
