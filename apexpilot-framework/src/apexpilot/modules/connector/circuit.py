"""出站熔断。

只作用于出站：入站是别人推给我们，没有「要不要发」的决策，没有可熔断的动作。
出站是主动打第三方，对方挂了还继续打就是雪崩，并把配额烧在必然失败的请求上。

三态与常见实现一致，但两处必须写对（规格 §2 判断点 4）：

- **「连续」不是「累计」**：一次成功就清零。累计计数下，一个偶发抖动的服务迟早会
  因历史失败堆到阈值被熔断，而它此刻明明正常。
- **半开只放一个**：放开全部等于没熔断——对方刚挂过，一拥而上会把它再打死一次。
  用锁内占位（``probing``）实现：第一个进入半开的调用拿探针，其余仍按 open 处理。

时钟可注入：测试不该靠 sleep 推进 ``open_seconds``。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Optional

__all__ = ("CLOSED", "HALF_OPEN", "OPEN", "CircuitBreaker")

CLOSED = "closed"
OPEN = "open"
HALF_OPEN = "half_open"


@dataclass
class _Entry:
    failures: int = 0
    #: 打开时刻。``None`` 表示 closed。
    opened_at: Optional[float] = None
    #: 半开时是否已有探针在飞。
    probing: bool = False


class CircuitBreaker:
    """按 ``key``（通常是通道名）分键的三态熔断器。"""

    __slots__ = ("_clock", "_entries", "_failure_threshold", "_lock", "_open_seconds")

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        open_seconds: float = 30.0,
        clock=time.monotonic,  # noqa: ANN001 - 可注入时钟，测试用
    ) -> None:
        if failure_threshold < 1:
            raise ValueError(f"failure_threshold 至少为 1，当前 {failure_threshold}")
        if open_seconds <= 0:
            raise ValueError(f"open_seconds 必须为正数，当前 {open_seconds}")
        self._failure_threshold = failure_threshold
        self._open_seconds = open_seconds
        self._clock = clock
        self._entries: dict[str, _Entry] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ 对外
    def allow(self, key: str) -> bool:
        """这次调用能不能发出去。半开时只有第一个调用能拿到探针。"""
        now = self._clock()
        with self._lock:
            entry = self._entries.setdefault(key, _Entry())
            if entry.opened_at is None:
                return True
            if now - entry.opened_at < self._open_seconds:
                return False
            if entry.probing:
                return False
            entry.probing = True
            return True

    def record_success(self, key: str) -> None:
        """成功：清零并关闭。半开探针成功也走这里。"""
        with self._lock:
            entry = self._entries.setdefault(key, _Entry())
            entry.failures = 0
            entry.opened_at = None
            entry.probing = False

    def record_failure(self, key: str) -> None:
        """失败：累计；到阈值就打开。半开探针失败则重新计时。"""
        now = self._clock()
        with self._lock:
            entry = self._entries.setdefault(key, _Entry())
            entry.failures += 1
            if entry.opened_at is not None or entry.failures >= self._failure_threshold:
                entry.opened_at = now
                entry.probing = False

    def state(self, key: str) -> str:
        """当前状态。到期未试探时返回 ``half_open``——那正是它此刻的语义。"""
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.opened_at is None:
                return CLOSED
            if now - entry.opened_at < self._open_seconds:
                return OPEN
            return HALF_OPEN

    def failures(self, key: str) -> int:
        with self._lock:
            entry = self._entries.get(key)
            return entry.failures if entry else 0

    def reset(self, key: Optional[str] = None) -> None:
        with self._lock:
            if key is None:
                self._entries.clear()
            else:
                self._entries.pop(key, None)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)
