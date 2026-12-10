"""指标聚合与统一埋点钩子（Q-24）。

设计约束（与内核纪律一致）：

- **无模块级状态**：聚合器是实例（:class:`MetricsRegistry`），随 App 走；两个 app 实例互不串样本。
- **未设钩子 = 整体关闭**：热路径只判断一次 ``hook is None``，不建字典、不取时钟。
  这是「嵌入式形态不被拖重」的硬要求（裁决原则 2）。
- **钩子同步且必须非阻塞**：它可能在中间件回调里被调用；阻塞就把尾延迟拖上去。
  钩子抛异常 → 只累加 :attr:`MetricsRegistry.dropped`，绝不抛给调用方。
- **不做 exporter**：Prometheus / OTel / statsd 一律由宿主在钩子里接。SDK 只保证
  「标准名 + 标准形状」，否则两套命名会让观测数据无法关联。

为什么不做模块级单例（看起来更方便）：一进程多实例是 SDK 的首验质量属性（QA-2），
模块级单例会让两个 app 的指标混在一起，且 import 时就有状态（违反 R6）。
"""

from __future__ import annotations

import random
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Mapping, Optional

__all__ = (
    "MetricSample",
    "MetricsRegistry",
    "METRIC_NAMES",
    "API_LATENCY",
    "LLM_LATENCY",
    "LLM_TOKENS",
    "TOOL_LATENCY",
    "SANDBOX_CPU",
    "SANDBOX_MEMORY",
    "WS_CONNECTIONS",
    "JOB_QUEUE",
    "ERROR_RATE",
    "PLUGIN_ERRORS",
    "MCP_ERRORS",
)

# --------------------------------------------------------------------- 标准名
#: 指标名只从这里取。新增指标必须先加进这张表，再写代码——两套命名是
#: 「观测数据无法关联」的根因，靠人自觉守不住。
API_LATENCY = "api_latency"
LLM_LATENCY = "llm_latency"
LLM_TOKENS = "llm_tokens"
TOOL_LATENCY = "tool_latency"
SANDBOX_CPU = "sandbox_cpu"
SANDBOX_MEMORY = "sandbox_memory"
WS_CONNECTIONS = "ws_connections"
JOB_QUEUE = "job_queue"
ERROR_RATE = "error_rate"
PLUGIN_ERRORS = "plugin_errors"
MCP_ERRORS = "mcp_errors"

#: 名称 → 类型。类型决定聚合方式（counter 求和、gauge 取最后值、timer 求和+计数）。
METRIC_NAMES: Mapping[str, str] = {
    API_LATENCY: "timer",
    LLM_LATENCY: "timer",
    LLM_TOKENS: "counter",
    TOOL_LATENCY: "timer",
    SANDBOX_CPU: "gauge",
    SANDBOX_MEMORY: "gauge",
    WS_CONNECTIONS: "gauge",
    JOB_QUEUE: "gauge",
    ERROR_RATE: "counter",
    PLUGIN_ERRORS: "counter",
    MCP_ERRORS: "counter",
}

_LABEL_OVERFLOW = "other"


@dataclass(frozen=True)
class MetricSample:
    """一次采样。钩子收到的就是这个形状。

    ``labels`` 用元组而不是字典：字典可变且不可哈希，既不能做聚合键也不能安全跨线程传递。
    """

    name: str
    kind: str
    value: float
    labels: tuple[tuple[str, str], ...] = ()
    ts: float = 0.0
    count: int = 1

    def as_dict(self) -> dict[str, Any]:
        """给 JSON 序列化用（宿主写日志 / 上报时省一次转换）。"""
        return {
            "name": self.name,
            "kind": self.kind,
            "value": self.value,
            "labels": dict(self.labels),
            "ts": self.ts,
            "count": self.count,
        }


Hook = Callable[[MetricSample], None]


@dataclass
class _Cell:
    """一个聚合槽：counter 求和、gauge 取最后值、timer 求和 + 计数。"""

    kind: str
    value: float = 0.0
    count: int = 0


class MetricsRegistry:
    """进程内的指标聚合器（按实例隔离）。

    典型用法::

        metrics = MetricsRegistry()
        metrics.set_hook(prometheus_observer)      # 不设 = 完全关闭
        metrics.counter(LLM_TOKENS, 128, route="smart", kind="out")
        with metrics.timer(API_LATENCY, route="/chat", status="200"):
            ...
    """

    __slots__ = (
        "_hook",
        "_clock",
        "_max_label_values",
        "_sample_rate",
        "_rand",
        "_cells",
        "_label_values",
        "_dropped",
    )

    def __init__(
        self,
        *,
        hook: Optional[Hook] = None,
        max_label_values: int = 20,
        sample_rate: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        rand: Callable[[], float] = random.random,
    ) -> None:
        if max_label_values < 1:
            raise ValueError("max_label_values 必须 >= 1")
        if not 0.0 < sample_rate <= 1.0:
            raise ValueError("sample_rate 必须在 (0, 1] 区间")
        self._hook: Optional[Hook] = hook
        self._clock = clock
        self._max_label_values = max_label_values
        self._sample_rate = sample_rate
        self._rand = rand
        self._cells: dict[tuple[str, tuple[tuple[str, str], ...]], _Cell] = {}
        self._label_values: dict[tuple[str, str], set[str]] = {}
        self._dropped = 0

    # ------------------------------------------------------------------ 开关
    @property
    def enabled(self) -> bool:
        """是否在记账。未设钩子时为 False——热路径据此短路。"""
        return self._hook is not None

    def set_hook(self, hook: Optional[Hook]) -> None:
        """接入/摘除钩子。传 ``None`` 即彻底关闭（不清理已有聚合值，供面板回看）。"""
        if hook is not None and not callable(hook):
            raise TypeError("metrics hook 必须可调用，或传 None 关闭")
        self._hook = hook

    @property
    def dropped(self) -> int:
        """钩子抛异常丢掉的样本数（旁路写入健康度，``apex doctor`` 会读）。"""
        return self._dropped

    def reset(self) -> None:
        """清空聚合值与计数。测试与试验台面板用。"""
        self._cells.clear()
        self._label_values.clear()
        self._dropped = 0

    # -------------------------------------------------------------- 记一笔
    def counter(self, name: str, value: float = 1.0, **labels: Any) -> None:
        """累计值。``llm_tokens`` / ``error_rate`` 这类用它。"""
        self._record(name, "counter", float(value), labels)

    def observe(self, name: str, value: float, **labels: Any) -> None:
        """记一次采样值（延迟 / token 这类 timer 指标）。

        ``timer()`` 是「进入-退出」形态，适用于能包住一段代码的调用点；已经算好毫秒数
        的调用方（如从响应里读到 usage、或从别的系统导入）用这个，不必为了记一笔而
        伪造一个 with 块。
        """
        self._record(name, "timer", float(value), labels)

    def gauge(self, name: str, value: float, **labels: Any) -> None:
        """瞬时值。连接数、队列长度这类用它（取最后一次写入）。"""
        self._record(name, "gauge", float(value), labels)

    def inc(self, name: str, **labels: Any) -> None:
        """gauge +1（连接建立）。"""
        self._record_delta(name, labels, 1.0)

    def dec(self, name: str, **labels: Any) -> None:
        """gauge -1（连接断开）。"""
        self._record_delta(name, labels, -1.0)

    @contextmanager
    def timer(self, name: str, **labels: Any) -> Iterator[None]:
        """耗时。异常也记一笔（多一个 ``outcome=error`` 标签），否则故障时的延迟数据全缺。"""
        if not self.enabled:
            yield
            return
        started = self._clock()
        try:
            yield
        except BaseException:
            self._record(
                name, "timer", self._clock() - started, {**labels, "outcome": "error"}
            )
            raise
        self._record(name, "timer", self._clock() - started, {**labels, "outcome": "ok"})

    # ------------------------------------------------------------------ 读
    def snapshot(self) -> tuple[MetricSample, ...]:
        """当前聚合结果（面板与测试用）。未设钩子时为已记过的部分仍可读。"""
        now = self._clock()
        return tuple(
            MetricSample(
                name=name,
                kind=cell.kind,
                value=cell.value,
                labels=labels,
                ts=now,
                count=cell.count,
            )
            for (name, labels), cell in sorted(self._cells.items())
        )

    # --------------------------------------------------------------- 内部
    def _record(self, name: str, kind: str, value: float, labels: Mapping[str, Any]) -> None:
        hook = self._hook
        if hook is None:
            return
        if kind != "gauge" and self._sample_rate < 1.0 and self._rand() > self._sample_rate:
            return
        key = (name, self._normalize(name, labels))
        cell = self._cells.get(key)
        if cell is None:
            cell = _Cell(kind=kind)
            self._cells[key] = cell
        if kind == "gauge":
            cell.value = value
        else:
            cell.value += value
        cell.count += 1
        self._emit(
            MetricSample(
                name=name,
                kind=kind,
                value=value,
                labels=key[1],
                ts=self._clock(),
            )
        )

    def _record_delta(self, name: str, labels: Mapping[str, Any], delta: float) -> None:
        """gauge 的增删：读旧值再写。没设钩子时直接返回，不碰字典。"""
        if not self.enabled:
            return
        key = (name, self._normalize(name, labels))
        current = self._cells[key].value if key in self._cells else 0.0
        self._record(name, "gauge", current + delta, labels)

    def _normalize(self, name: str, labels: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
        """标签规范化 + 基数上限。

        超过 ``max_label_values`` 个取值的标签一律归入 ``other``：不设上限时
        某个每天新生成的 id 会把宿主 TSDB 打爆（label explosion）。
        """
        out: list[tuple[str, str]] = []
        for raw_key, raw_value in labels.items():
            key = str(raw_key)
            value = "" if raw_value is None else str(raw_value)
            bucket = self._label_values.setdefault((name, key), set())
            if value not in bucket:
                if len(bucket) >= self._max_label_values:
                    value = _LABEL_OVERFLOW
                else:
                    bucket.add(value)
            out.append((key, value))
        out.sort()
        return tuple(out)

    def _emit(self, sample: MetricSample) -> None:
        hook = self._hook
        if hook is None:  # pragma: no cover - 调用前已判断，防御性保留
            return
        try:
            hook(sample)
        except Exception:  # noqa: BLE001 - 旁路写入失败绝不拖垮业务
            self._dropped += 1
