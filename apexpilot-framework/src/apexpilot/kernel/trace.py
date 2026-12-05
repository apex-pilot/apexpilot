"""追踪与指标：生成 / 传播 trace 上下文，记录 span 与指标。

边界：

- **不做网络导出**：导出交给实现 :class:`SpanExporter` 的 adapters（可转 OTLP）；
- 不做采样策略、不解析 OTLP、不起后台线程——这些都属于 adapters 或宿主；
- 没有 exporter 时降级为内存留存（:meth:`Tracer.spans`），不报错：这是“无依赖可跑”
  的要求，也是调试时最实用的形态。

与日志的衔接：:class:`TraceLogFilter` 把当前 span 的 ``trace_id`` 写进 ``LogRecord``，
字段名用 ``kernel/logging`` 约定的 ``TRACE_ID_ATTR``，formatter 无需改。过滤器持有的是
**某个 Tracer 实例**，所以多 app 各自的 logger 拿到各自的 trace。
"""

from __future__ import annotations

import contextvars
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Protocol, runtime_checkable

from .logging import TRACE_ID_ATTR

__all__ = (
    "TraceContext",
    "Span",
    "SpanExporter",
    "Tracer",
    "Metrics",
    "TraceLogFilter",
)

#: span_id 的十六进制位数（trace_id 用 uuid4().hex 全 32 位）。
_SPAN_ID_LEN = 16

#: span 的状态取值：正常 / 出错。只允许这两个，便于导出侧聚合。
_STATUS_OK = "ok"
_STATUS_ERROR = "error"
_STATUSES = frozenset({_STATUS_OK, _STATUS_ERROR})


@dataclass(frozen=True)
class TraceContext:
    """跨调用传递的追踪上下文：只带 id，不带业务数据。"""

    trace_id: str
    span_id: str
    parent_span_id: str | None = None


@dataclass
class Span:
    """一个执行片段。``end`` 为 ``None`` 表示尚未结束。"""

    name: str
    trace_id: str
    span_id: str
    parent_span_id: str | None
    start: float
    end: float | None = None
    #: 自定义属性。**当前 Tracer 不往里写**（没有 set_attribute），导出器读到的是空字典。
    #: 审计（2026-12-05）判为「空壳但不删」：真做 OTLP 导出时属性是必需品，该补写入 API
    #: 而不是删字段——删了以后要加回来还得抬 ABI。
    attributes: dict[str, Any] = field(default_factory=dict)
    status: str = _STATUS_OK
    error: str | None = None

    @property
    def duration(self) -> float:
        """耗时（秒）；未结束时按“到现在为止”计算。"""
        return (self.end if self.end is not None else time.time()) - self.start


@runtime_checkable
class SpanExporter(Protocol):
    """span 导出接口。实现在 adapters（OTLP / 日志 / 文件）。

    实现方不得抛异常影响业务；即便抛了，:class:`Tracer` 也会吞掉并计数，
    但把“可能失败”的责任放在实现侧更可靠。
    """

    def export(self, span: Span) -> None:
        """导出一个已结束的 span。"""
        ...  # pragma: no cover - 协议声明


class Tracer:
    """span 生成与留存，**归属单个 app**。

    活动 span 栈存放在实例自己的 ``ContextVar`` 里：它是运行期上下文，不是 app 状态，
    因此协程 / 线程并发时各自的栈互不串，也不会被别的 app 看到。
    """

    __slots__ = ("_app_id", "_exporter", "_spans", "_stack", "_export_errors", "_lock")

    def __init__(self, app_id: str, exporter: Optional[SpanExporter] = None) -> None:
        self._app_id = app_id
        self._exporter = exporter
        self._spans: list[Span] = []
        self._stack: contextvars.ContextVar[tuple[Span, ...]] = contextvars.ContextVar(
            f"apexpilot_trace_stack_{id(self)}", default=()
        )
        self._export_errors = 0
        self._lock = threading.RLock()

    @property
    def app_id(self) -> str:
        """本 tracer 归属的 app 标识。"""
        return self._app_id

    @property
    def export_errors(self) -> int:
        """导出失败的累计次数（导出失败不影响业务，靠这个计数暴露问题）。"""
        with self._lock:
            return self._export_errors

    def start_span(self, name: str, parent: Optional[TraceContext] = None) -> Span:
        """开一个 span 并压入活动栈。

        :param name: span 名（模块 / 操作名，建议 ``module.operation``）
        :param parent: 显式父上下文；``None`` 表示沿用当前活动 span，无活动 span 则新建 trace
        """
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"span 名必须是非空字符串，当前为 {name!r}")
        ctx = parent if parent is not None else self.current()
        trace_id = ctx.trace_id if ctx is not None else uuid.uuid4().hex
        parent_span_id = ctx.span_id if ctx is not None else None
        span = Span(
            name=name.strip(),
            trace_id=trace_id,
            span_id=uuid.uuid4().hex[:_SPAN_ID_LEN],
            parent_span_id=parent_span_id,
            start=time.time(),
        )
        stack = self._stack.get()
        self._stack.set(stack + (span,))
        return span

    def end_span(self, span: Span, status: str = _STATUS_OK, error: str | None = None) -> None:
        """结束 span：补时间与状态、出栈、留存，并在配了 exporter 时导出。

        导出失败只累加 :attr:`export_errors`，不向上抛——观测设施坏了不能连带业务失败。
        """
        if status not in _STATUSES:
            raise ValueError(f"status 只能是 {sorted(_STATUSES)}，当前为 {status!r}")
        span.end = time.time()
        span.status = status
        span.error = error
        stack = self._stack.get()
        if any(item is span for item in stack):
            self._stack.set(tuple(item for item in stack if item is not span))
        with self._lock:
            self._spans.append(span)
        if self._exporter is not None:
            try:
                self._exporter.export(span)
            except Exception:  # noqa: BLE001 - 导出失败不得影响业务
                with self._lock:
                    self._export_errors += 1

    def current(self) -> TraceContext | None:
        """当前活动 span 的上下文；没有活动 span 时返回 ``None``。"""
        stack = self._stack.get()
        if not stack:
            return None
        top = stack[-1]
        return TraceContext(
            trace_id=top.trace_id,
            span_id=top.span_id,
            parent_span_id=top.parent_span_id,
        )

    def spans(self) -> tuple[Span, ...]:
        """已结束 span 的内存留存（按结束顺序）。"""
        with self._lock:
            return tuple(self._spans)

    def log_filter(self) -> "TraceLogFilter":
        """返回把当前 ``trace_id`` 写进日志记录的过滤器，挂到本 app 的 logger 上即可。"""
        return TraceLogFilter(self)

    def clear(self) -> None:
        """丢弃内存留存与活动栈（长跑进程定期清理用）。"""
        with self._lock:
            self._spans.clear()
        self._stack.set(())

    def __repr__(self) -> str:
        return f"Tracer(app_id={self._app_id!r}, spans={len(self.spans())})"


class TraceLogFilter(logging.Filter):
    """给日志记录补 ``trace_id``（取自某个 Tracer 的当前 span）。

    不覆盖调用方已显式设置的值：显式传值优先于“当前 span”。
    """

    def __init__(self, tracer: Tracer) -> None:
        super().__init__()
        self._tracer = tracer

    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(record, TRACE_ID_ATTR, None):
            ctx = self._tracer.current()
            setattr(record, TRACE_ID_ATTR, ctx.trace_id if ctx is not None else None)
        return True


class Metrics:
    """极简指标聚合：counter 累加、gauge 覆盖、histogram 记次数 / 总和 / 均值。

    只在内存里聚合（:meth:`snapshot`），不做周期性上报——上报由 adapters 按 snapshot 拉取。
    ``labels`` 参与指标键，键内按名字排序，保证同一组标签永远对应同一个键。
    """

    __slots__ = ("_app_id", "_counters", "_gauges", "_histograms", "_lock")

    def __init__(self, app_id: str = "") -> None:
        self._app_id = app_id
        self._counters: dict[str, float] = {}
        self._gauges: dict[str, float] = {}
        self._histograms: dict[str, list[float]] = {}
        self._lock = threading.RLock()

    @property
    def app_id(self) -> str:
        """本指标容器归属的 app 标识。"""
        return self._app_id

    def counter(self, name: str, value: int = 1, **labels: str) -> None:
        """累加计数（只增不减）。"""
        key = _metric_key(name, labels)
        with self._lock:
            self._counters[key] = self._counters.get(key, 0.0) + float(value)

    def gauge(self, name: str, value: float, **labels: str) -> None:
        """设置瞬时值（后写覆盖前写）。"""
        key = _metric_key(name, labels)
        with self._lock:
            self._gauges[key] = float(value)

    def histogram(self, name: str, value: float, **labels: str) -> None:
        """记录一次观测值；快照里给出次数、总和、均值与最大值。"""
        key = _metric_key(name, labels)
        with self._lock:
            self._histograms.setdefault(key, []).append(float(value))

    def snapshot(self) -> Mapping[str, float]:
        """当前全部指标的只读副本（键形如 ``name{a=1}``、``name.count``）。"""
        with self._lock:
            counters = dict(self._counters)
            gauges = dict(self._gauges)
            histograms = {key: tuple(values) for key, values in self._histograms.items()}
        result: dict[str, float] = {}
        result.update(counters)
        result.update(gauges)
        for key, values in histograms.items():
            total = sum(values)
            result[f"{key}.count"] = float(len(values))
            result[f"{key}.sum"] = total
            result[f"{key}.avg"] = total / len(values) if values else 0.0
            result[f"{key}.max"] = max(values) if values else 0.0
        return result

    def clear(self) -> None:
        """丢弃全部聚合值。"""
        with self._lock:
            self._counters.clear()
            self._gauges.clear()
            self._histograms.clear()

    def __repr__(self) -> str:
        return f"Metrics(app_id={self._app_id!r}, keys={len(self.snapshot())})"


def _metric_key(name: str, labels: Mapping[str, str]) -> str:
    """拼指标键：无标签时就是名字，有标签时按标签名排序后拼在花括号里。"""
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"指标名必须是非空字符串，当前为 {name!r}")
    if not labels:
        return name.strip()
    parts = ",".join(f"{key}={labels[key]}" for key in sorted(labels))
    return f"{name.strip()}{{{parts}}}"
