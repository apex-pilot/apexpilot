"""入站去重。

Webhook 重试是常态：我们处理慢，发送方就重发，同一条消息会来第二次。
没有去重，同一句话会被处理两遍——重复回复、重复扣费、重复建任务，
而这类问题在日志里看起来像「用户说了两次」，极难定位。

三条实现约定（规格 §4）：

- **按 TTL 过期**：重试窗口是分钟级，不是永久。永久去重会把「同一 id 被复用于
  新消息」的通道（有的平台复用会话内序号）永久吞掉——那比重复处理更难发现。
- **容量上限**：去重表是内存结构，不设上限就是内存泄漏。超限淘汰最旧的。
- **惰性清理**：``mark`` 时顺手清，不开后台线程。SDK 不该为了几百个键常驻线程。
"""

from __future__ import annotations

import threading
import time
from typing import Optional, Protocol, runtime_checkable

__all__ = ("DedupeStore", "InMemoryDedupe")


@runtime_checkable
class DedupeStore(Protocol):
    """去重存储。同步：它是内存结构，不是外部服务。"""

    def mark(self, key: str, *, now: Optional[float] = None) -> tuple[bool, Optional[float]]:
        """标记并返回 ``(是否首次, 首次时间)``。已存在且未过期时返回 ``(False, 首次时间)``。"""
        ...


class InMemoryDedupe:
    """只用标准库的去重表：dict 保持插入序，头部就是最旧的。"""

    __slots__ = ("_clock", "_items", "_lock", "_max_items", "_ttl")

    def __init__(
        self,
        *,
        max_items: int = 2000,
        ttl: Optional[float] = 3600.0,
        clock=time.monotonic,  # noqa: ANN001 - 可注入时钟，测试用
    ) -> None:
        if max_items < 1:
            raise ValueError(f"max_items 至少为 1，当前 {max_items}")
        if ttl is not None and ttl <= 0:
            raise ValueError(f"ttl 必须为正数或 None，当前 {ttl}")
        self._max_items = max_items
        self._ttl = ttl
        self._clock = clock
        self._items: dict[str, float] = {}
        self._lock = threading.Lock()

    def mark(self, key: str, *, now: Optional[float] = None) -> tuple[bool, Optional[float]]:
        """``now`` 不传时取注入的时钟；传了就用它（并发场景下由调用方统一时间）。"""
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"去重键必须是非空字符串，当前 {key!r}")
        current = self._clock() if now is None else now
        with self._lock:
            self._prune(current)
            seen_at = self._items.get(key)
            if seen_at is not None and not self._expired(seen_at, current):
                return False, seen_at
            # 不存在，或已过期（过期后同一 id 再来算新消息）
            self._items.pop(key, None)
            self._make_room()
            self._items[key] = current
            return True, None

    def size(self) -> int:
        with self._lock:
            return len(self._items)

    def clear(self) -> int:
        with self._lock:
            count = len(self._items)
            self._items.clear()
            return count

    # ------------------------------------------------------------------ 内部
    def _expired(self, seen_at: float, now: float) -> bool:
        return self._ttl is not None and now - seen_at > self._ttl

    def _prune(self, now: float) -> None:
        """从头部清过期项。插入序即首次时间序，遇到未过期的就可以停。"""
        if self._ttl is None:
            return
        while self._items:
            oldest_key = next(iter(self._items))
            if not self._expired(self._items[oldest_key], now):
                return
            del self._items[oldest_key]

    def _make_room(self) -> None:
        while len(self._items) >= self._max_items:
            del self._items[next(iter(self._items))]
