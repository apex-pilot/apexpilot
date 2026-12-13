"""用量计量。

回答三个问题：这次调用花了多少、某个租户总共花了多少、还能不能再花。

与 ``kernel/scheduler`` 一样是**内核能力**，不进 ``AppContext``：宿主按需持有
``Meter`` 实例，不在内核里保存模块级状态（硬约束 2）。
"""

from __future__ import annotations

from .cost import (
    AGGREGATION_DIMENSIONS,
    CostBreakdown,
    UsageAggregator,
    UsageRecord,
    cost_of_tokens,
)
from .errors import MeteringError, QuotaExceededError
from .meter import Meter, Recorder
from .models import MeterEntry, Quota, UsageEvent, UsageTotal, utc_now

__all__ = (
    "AGGREGATION_DIMENSIONS",
    "CostBreakdown",
    "Meter",
    "MeterEntry",
    "MeteringError",
    "Quota",
    "QuotaExceededError",
    "Recorder",
    "UsageAggregator",
    "UsageRecord",
    "UsageEvent",
    "UsageTotal",
    "cost_of_tokens",
    "utc_now",
)
