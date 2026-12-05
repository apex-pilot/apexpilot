"""追踪与指标：无 exporter 降级、current 生命周期、导出失败隔离、metrics 快照。"""

from __future__ import annotations

import logging
import re

from apexpilot.kernel import Metrics, Span, Tracer
from apexpilot.kernel.logging import TRACE_ID_ATTR
from apexpilot.kernel.trace import TraceContext, TraceLogFilter

_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_HEX16 = re.compile(r"^[0-9a-f]{16}$")


class _RecordingExporter:
    def __init__(self) -> None:
        self.exported: list[Span] = []

    def export(self, span: Span) -> None:
        self.exported.append(span)


class _FailingExporter:
    def __init__(self) -> None:
        self.calls = 0

    def export(self, span: Span) -> None:
        self.calls += 1
        raise RuntimeError("导出端已经挂了")


def _record() -> logging.LogRecord:
    return logging.LogRecord(
        name="apexpilot.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="hello",
        args=(),
        exc_info=None,
    )


# ------------------------------------------------------------------ 无 exporter
def test_spans_are_kept_in_memory_without_exporter() -> None:
    tracer = Tracer("app-a")
    span = tracer.start_span("module.run")
    tracer.end_span(span)

    assert tracer.spans() == (span,)
    assert span.end is not None
    assert span.duration >= 0


def test_ids_follow_expected_shape() -> None:
    tracer = Tracer("app-a")
    root = tracer.start_span("module.run")
    child = tracer.start_span("module.child")

    assert _HEX32.match(root.trace_id)
    assert _HEX16.match(root.span_id)
    assert child.trace_id == root.trace_id
    # 子 span 的父就是当时的活动 span
    assert child.parent_span_id == root.span_id


# ---------------------------------------------------------------- current 生命周期
def test_current_tracks_active_span() -> None:
    tracer = Tracer("app-a")
    assert tracer.current() is None

    outer = tracer.start_span("outer")
    assert isinstance(tracer.current(), TraceContext)
    assert tracer.current().span_id == outer.span_id

    inner = tracer.start_span("inner")
    assert tracer.current().span_id == inner.span_id

    tracer.end_span(inner)
    assert tracer.current().span_id == outer.span_id

    tracer.end_span(outer)
    assert tracer.current() is None


def test_explicit_parent_wins_over_active_span() -> None:
    tracer = Tracer("app-a")
    parent = TraceContext(trace_id="a" * 32, span_id="b" * 16)

    span = tracer.start_span("child", parent=parent)

    assert span.trace_id == "a" * 32
    assert span.parent_span_id == "b" * 16


# ------------------------------------------------------------------ 导出失败隔离
def test_exporter_receives_finished_span() -> None:
    exporter = _RecordingExporter()
    tracer = Tracer("app-a", exporter=exporter)
    span = tracer.start_span("module.run")

    tracer.end_span(span, status="error", error="业务异常")

    assert exporter.exported == [span]
    assert span.status == "error"
    assert span.error == "业务异常"


def test_exporter_failure_does_not_raise() -> None:
    exporter = _FailingExporter()
    tracer = Tracer("app-a", exporter=exporter)
    span = tracer.start_span("module.run")

    tracer.end_span(span)  # 不抛

    assert exporter.calls == 1
    assert tracer.export_errors == 1
    assert tracer.spans() == (span,)


def test_unknown_status_is_rejected() -> None:
    tracer = Tracer("app-a")
    span = tracer.start_span("module.run")

    try:
        tracer.end_span(span, status="weird")
    except ValueError:
        pass
    else:  # pragma: no cover - 走到这里说明校验失效
        raise AssertionError("非法 status 应被拒绝")


# ------------------------------------------------------------------- 日志打通
def test_log_filter_injects_trace_id() -> None:
    tracer = Tracer("app-p")
    log_filter = TraceLogFilter(tracer)

    outside = _record()
    log_filter.filter(outside)
    assert getattr(outside, TRACE_ID_ATTR) is None

    span = tracer.start_span("module.run")
    inside = _record()
    log_filter.filter(inside)
    assert getattr(inside, TRACE_ID_ATTR) == span.trace_id


def test_tracers_do_not_share_state() -> None:
    first = Tracer("app-a")
    second = Tracer("app-b")

    first.start_span("only-first")

    assert first.current() is not None
    assert second.current() is None
    assert second.spans() == ()


# ---------------------------------------------------------------------- 指标
def test_metrics_snapshot_aggregates() -> None:
    metrics = Metrics("app-a")
    metrics.counter("requests", 2, route="/ask")
    metrics.counter("requests", 3, route="/ask")
    metrics.gauge("queue_depth", 7)
    metrics.histogram("latency_ms", 10)
    metrics.histogram("latency_ms", 30)

    snapshot = metrics.snapshot()

    assert snapshot["requests{route=/ask}"] == 5
    assert snapshot["queue_depth"] == 7
    assert snapshot["latency_ms.count"] == 2
    assert snapshot["latency_ms.sum"] == 40
    assert snapshot["latency_ms.avg"] == 20
    assert snapshot["latency_ms.max"] == 30


def test_metrics_labels_are_order_insensitive() -> None:
    metrics = Metrics("app-a")
    metrics.counter("requests", 1, a="1", b="2")
    metrics.counter("requests", 1, b="2", a="1")

    assert metrics.snapshot()["requests{a=1,b=2}"] == 2


def test_metrics_snapshot_is_a_copy() -> None:
    metrics = Metrics("app-a")
    metrics.counter("requests")

    snapshot = metrics.snapshot()
    snapshot["requests"] = 99

    assert metrics.snapshot()["requests"] == 1
