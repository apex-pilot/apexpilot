"""执行预算：上限声明 + 执行期累计 + 超限判定。

## 为什么是 SDK 原语

「这次执行最多花多少 token / 多少钱 / 多少轮」是**任何** agent 运行时都要回答的问题，
与业务无关：谁是调用方、预算从哪来（租户配额、套餐、用户手填）都是宿主决定，但
「怎么累计、怎么判超、超了报什么」必须只有一套实现——否则同一份预算在两个入口
给出不同结论（一个按 ``>`` 一个按 ``>=``），用户看到的是「额度还剩 1 却调不动」。

## 与 ``kernel.metering`` 的分工

``metering`` 是**计费台账**：按租户/时间段累计用量、对账、出账单；
本模块是**单次执行的刹车**：执行开始前声明上限，每步前检查，超了立刻停。
两者记录的数字可以不同（台账含历史、预算只看本次），不要互相替代。

## 与 ``agentkit.context.ContextBudget`` 的分工

``ContextBudget`` 只管**上下文窗口**（prompt 能塞多少 token）；
本模块的 ``max_tokens`` 管**整次执行累计消耗**（含多轮 LLM + 工具返回）。
一个执行可能每轮都在窗口内，但累计早就超预算——这是两种不同的越界。

## 继承语义

子执行（spawn / 子图）用 :meth:`Budget.inherited` 收紧父预算：**只能更严，不能放松**。
反过来（子执行把自己的上限调大）会让「父层设的总额度」形同虚设，是预算体系最常见的
失效方式。

## 两个判定入口，别再各写一份

``exceeded()`` 与 ``exhausted()`` 差在边界那一格，不是笔误：

- :meth:`BudgetTracker.exceeded` —— **事后刹车**。动作已经发生，问「现在是否已经超了」。
  消耗量正好用满不算超（``>``），否则最后一次合法调用会被判成越界。
- :meth:`BudgetTracker.exhausted` —— **准入判定**。动作还没发生，问「还能不能再做一次」。
  额度正好用尽就不能再开新动作（``>=``），否则会多花出整整一次调用的量。

两者都用「同一份累计数字」，宿主编排层按语义选一个调用，不要自己写比较。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Optional

__all__ = (
    "Budget",
    "BudgetExceededError",
    "BudgetTracker",
    "is_under_budget",
)


class BudgetExceededError(RuntimeError):
    """预算超限。"""


@dataclass
class Budget:
    """预算上限声明（``None`` 表示不限制该维度）。"""

    max_tokens: Optional[int] = None
    """最大 token 消耗（整次执行累计）。"""

    max_cost: Optional[float] = None
    """最大费用。"""

    max_turns: Optional[int] = None
    """最大轮次（LLM 对话轮）。"""

    max_tool_calls: Optional[int] = None
    """最大工具调用次数。"""

    max_duration: Optional[float] = None
    """最大执行时长（秒）。"""

    max_depth: Optional[int] = None
    """最大 spawn 深度。"""

    max_children: Optional[int] = None
    """最大子执行数。"""

    max_concurrency: Optional[int] = None
    """最大并发数。"""

    deadline: Optional[float] = None
    """绝对截止时间戳（epoch 秒）。"""

    def is_unlimited(self) -> bool:
        """全部维度都不限制。"""
        return all(
            v is None
            for v in (
                self.max_tokens,
                self.max_cost,
                self.max_turns,
                self.max_tool_calls,
                self.max_duration,
                self.max_depth,
                self.max_children,
                self.max_concurrency,
                self.deadline,
            )
        )

    def inherited(self, parent: Optional["Budget"]) -> "Budget":
        """子执行继承父预算：父限制不放松，``None`` 维度的子限制生效。"""
        if parent is None:
            return Budget(
                max_tokens=self.max_tokens,
                max_cost=self.max_cost,
                max_turns=self.max_turns,
                max_tool_calls=self.max_tool_calls,
                max_duration=self.max_duration,
                max_depth=self.max_depth,
                max_children=self.max_children,
                max_concurrency=self.max_concurrency,
                deadline=self.deadline,
            )
        return Budget(
            max_tokens=_min_or(parent.max_tokens, self.max_tokens),
            max_cost=_min_or(parent.max_cost, self.max_cost),
            max_turns=_min_or(parent.max_turns, self.max_turns),
            max_tool_calls=_min_or(parent.max_tool_calls, self.max_tool_calls),
            max_duration=_min_or(parent.max_duration, self.max_duration),
            max_depth=_min_or(parent.max_depth, self.max_depth),
            max_children=_min_or(parent.max_children, self.max_children),
            max_concurrency=_min_or(parent.max_concurrency, self.max_concurrency),
            deadline=_min_or(parent.deadline, self.deadline),
        )

    def to_dict(self) -> dict:
        return {
            "max_tokens": self.max_tokens,
            "max_cost": self.max_cost,
            "max_turns": self.max_turns,
            "max_tool_calls": self.max_tool_calls,
            "max_duration": self.max_duration,
            "max_depth": self.max_depth,
            "max_children": self.max_children,
            "max_concurrency": self.max_concurrency,
            "deadline": self.deadline,
        }


def _min_or(a: Optional[float], b: Optional[float]) -> Optional[float]:
    """两个上限取更严的一个；``None`` 表示该侧不限制。"""
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


@dataclass
class BudgetTracker:
    """执行期预算累计器（可变状态）。"""

    budget: Budget = field(default_factory=Budget)
    tokens_used: int = 0
    cost_used: float = 0.0
    turns: int = 0
    tool_calls: int = 0
    children_spawned: int = 0
    concurrency_peak: int = 0
    _started_at: Optional[float] = None

    def __post_init__(self) -> None:
        if self.budget is None:
            self.budget = Budget()

    def start(self) -> None:
        """记录起点（幂等：重复调用不重置，避免「反复 start 把已耗时清零」）。"""
        if self._started_at is None:
            self._started_at = time.time()

    @property
    def elapsed_seconds(self) -> float:
        if self._started_at is None:
            return 0.0
        return time.time() - self._started_at

    def add_tokens(self, n: int) -> None:
        self.tokens_used += max(0, int(n))

    def add_cost(self, amount: float) -> None:
        self.cost_used += max(0.0, float(amount))

    def add_turn(self) -> None:
        self.turns += 1

    def add_tool_call(self) -> None:
        self.tool_calls += 1

    def add_child(self) -> None:
        self.children_spawned += 1

    def track_concurrency(self, current: int) -> None:
        """记录并发峰值（调用方传当前并发数，本类只留最大值）。"""
        self.concurrency_peak = max(self.concurrency_peak, current)

    def exceeded(self) -> Optional[str]:
        """返回超限维度描述；未超限返回 ``None``。

        维度判定用 ``>=`` / ``>`` 的取舍按语义分：
        - 计数器类（turns / tool_calls / children）在「达到」上限时就该停——
          上限 10 意味着最多做 10 次，第 11 次不应发生；
        - 消耗量类（tokens / cost / duration / concurrency）在「超过」时才停，
          正好用满不算超。
        """
        b = self.budget
        now = time.time()
        if b.deadline is not None and now > b.deadline:
            return "deadline exceeded"
        if b.max_tokens is not None and self.tokens_used > b.max_tokens:
            return f"token budget exceeded ({self.tokens_used}/{b.max_tokens})"
        if b.max_cost is not None and self.cost_used > b.max_cost:
            return f"cost budget exceeded ({self.cost_used:.4f}/{b.max_cost})"
        if b.max_turns is not None and self.turns >= b.max_turns:
            return f"turn budget exceeded ({self.turns}/{b.max_turns})"
        if b.max_tool_calls is not None and self.tool_calls >= b.max_tool_calls:
            return f"tool-call budget exceeded ({self.tool_calls}/{b.max_tool_calls})"
        if b.max_duration is not None and self.elapsed_seconds > b.max_duration:
            return f"duration budget exceeded ({self.elapsed_seconds:.1f}s/{b.max_duration}s)"
        if b.max_children is not None and self.children_spawned >= b.max_children:
            return f"children budget exceeded ({self.children_spawned}/{b.max_children})"
        if b.max_concurrency is not None and self.concurrency_peak > b.max_concurrency:
            return f"concurrency budget exceeded ({self.concurrency_peak}/{b.max_concurrency})"
        return None

    def check(self) -> None:
        """超限即抛 :class:`BudgetExceededError`（执行器每步前调用）。"""
        reason = self.exceeded()
        if reason:
            raise BudgetExceededError(reason)

    def exhausted(self) -> Optional[str]:
        """**准入**判定：返回下一个动作是否已被预算挡住；没挡住返回 ``None``。

        与 :meth:`exceeded` 的区别只在边界：消耗量类用 ``>=``（额度正好用满就不能
        再开一次新动作），截止时间用 ``now >= deadline``（到点即停）。

        典型调用点：「要不要再派一个子 agent」「还能不能发起下一次工具调用」——这类
        问题问的是**还能不能做**，不是**是否已经超了**。

        **并发不参与准入**：并发是「容量」不是「消耗」——满了应当**等**，不该拒绝
        （拒绝会让调用方把并发上限当成错误处理）。``max_concurrency`` 只在
        :meth:`exceeded` 里作异常告警（峰值真超了说明宿主没拦住），以及进快照。
        """
        b = self.budget
        now = time.time()
        if b.deadline is not None and now >= b.deadline:
            return "deadline exceeded"
        if b.max_tokens is not None and self.tokens_used >= b.max_tokens:
            return f"token budget exhausted ({self.tokens_used}/{b.max_tokens})"
        if b.max_cost is not None and self.cost_used >= b.max_cost:
            return f"cost budget exhausted ({self.cost_used:.4f}/{b.max_cost})"
        if b.max_turns is not None and self.turns >= b.max_turns:
            return f"turn budget exhausted ({self.turns}/{b.max_turns})"
        if b.max_tool_calls is not None and self.tool_calls >= b.max_tool_calls:
            return f"tool-call budget exhausted ({self.tool_calls}/{b.max_tool_calls})"
        if b.max_duration is not None and self.elapsed_seconds >= b.max_duration:
            return f"duration budget exhausted ({self.elapsed_seconds:.1f}s/{b.max_duration}s)"
        if b.max_children is not None and self.children_spawned >= b.max_children:
            return f"children budget exhausted ({self.children_spawned}/{b.max_children})"
        return None

    def ensure_room(self) -> None:
        """准入不通过即抛 :class:`BudgetExceededError`（对应 :meth:`exhausted`）。"""
        reason = self.exhausted()
        if reason:
            raise BudgetExceededError(reason)

    def snapshot(self) -> dict:
        return {
            "tokens_used": self.tokens_used,
            "cost_used": round(self.cost_used, 6),
            "turns": self.turns,
            "tool_calls": self.tool_calls,
            "children_spawned": self.children_spawned,
            "concurrency_peak": self.concurrency_peak,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "budget": self.budget.to_dict(),
        }


def is_under_budget(tracker: BudgetTracker) -> bool:
    """是否仍在预算内。"""
    return tracker.exceeded() is None
