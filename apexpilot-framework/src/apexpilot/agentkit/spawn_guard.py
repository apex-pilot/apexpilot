"""子 Agent 派生守卫：深度 / 子数 / 并发 / 预算的准入判定。

一个 agent 能派生 agent，就有了两种失控方式：

1. **无限递归**——A 委派 B、B 委派 C……直到进程爆栈或配额耗尽；
2. **静默超支**——派生本身是成功的一次调用，但十条并行子链各自买了同一份配额。

所以这里把「还能不能再开一个」收敛成一个判定点（:meth:`SpawnState.acquire`），
而不是让每个委派入口各自检查一遍。判定依据是 :class:`~apexpilot.kernel.budget.Budget`：

- **准入用 ``exhausted`` 语义，不是 ``exceeded``**：派生子 agent 问的是「还能不能再开一次」，
  额度正好用满就该挡（``>=``）；``exceeded`` 那种事后刹车语义在这里已经晚了；
- **并发槽位要能等**：同时运行的子 agent 上限满了以后，调用方是等还是拒，取决于宿主
  的排队策略。SDK 提供带唤醒的等待（:meth:`SpawnState.acquire` 内阻塞），但**进程级注册表
  与「根执行有哪些」留给宿主**——SDK 不持有全局可变状态。

计数与预算判定都由 :class:`~apexpilot.kernel.budget.BudgetTracker` 持有，本模块不重复实现。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional

from ..kernel.budget import Budget, BudgetTracker

__all__ = (
    "SpawnLimitError",
    "SpawnLimits",
    "SpawnRegistry",
    "SpawnState",
    "limit_of",
    "root_key_for",
)

#: SDK ``exhausted()`` 的首词 → 对外暴露的限额名（``SpawnLimitError.limit``）。
_REASON_TO_LIMIT = (
    ("deadline", "deadline"),
    ("token", "max_tokens"),
    ("cost", "max_cost"),
    ("turn", "max_turns"),
    ("tool-call", "max_tool_calls"),
    ("duration", "max_duration"),
    ("children", "max_children"),
    ("concurrency", "max_concurrency"),
)


def limit_of(reason: str) -> str:
    """把 SDK 的 ``exhausted`` 理由首词翻成限额名（未知理由返回空串）。"""
    for prefix, name in _REASON_TO_LIMIT:
        if reason.startswith(prefix):
            return name
    return ""


class SpawnLimitError(Exception):
    """Spawn 超限（深度 / 子数 / 并发 / 预算 / 截止时间）。"""

    def __init__(self, reason: str, limit: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.limit = limit


@dataclass
class SpawnLimits:
    """单次根执行的派生限额（子链继承时取更紧者）。

    **字段名是稳定的对外形**（``deadline_ts`` 是 epoch 秒）；换算成
    :class:`~apexpilot.kernel.budget.Budget` 只在这里做一次，调用方不需要知道
    SDK 的字段命名。限额数值的来源（环境变量 / 配置文件 / 请求参数）由宿主决定：

        limits = SpawnLimits(max_depth=3, max_children=16)      # 直接给
        limits = SpawnLimits.from_budget(budget)                # 从已有预算翻

    ``None`` 表示不设该维度上限（而不是 0——0 是「一个都不许」）。
    """

    max_depth: Optional[int] = None
    max_children: Optional[int] = None
    max_concurrency: Optional[int] = None
    max_tokens: Optional[int] = None
    max_cost: Optional[float] = None
    max_tool_calls: Optional[int] = None
    deadline_ts: Optional[float] = None  # epoch 秒；None=无截止

    def to_budget(self) -> Budget:
        return Budget(
            max_depth=self.max_depth,
            max_children=self.max_children,
            max_concurrency=self.max_concurrency,
            max_tokens=self.max_tokens,
            max_cost=self.max_cost,
            max_tool_calls=self.max_tool_calls,
            deadline=self.deadline_ts,
        )

    @classmethod
    def from_budget(cls, budget: Budget) -> "SpawnLimits":
        return cls(
            max_depth=budget.max_depth,
            max_children=budget.max_children,
            max_concurrency=budget.max_concurrency,
            max_tokens=budget.max_tokens,
            max_cost=budget.max_cost,
            max_tool_calls=budget.max_tool_calls,
            deadline_ts=budget.deadline,
        )

    def inherited(self, parent: "SpawnLimits | None") -> "SpawnLimits":
        """子链继承：取父/子中更紧的约束（判定在 :meth:`Budget.inherited`）。"""
        if parent is None:
            return self
        return SpawnLimits.from_budget(self.to_budget().inherited(parent.to_budget()))


@dataclass
class SpawnState:
    """一次根执行的派生计数与并发槽位。

    计数与预算判定由 :class:`BudgetTracker` 持有；本类只加「锁 + 阻塞等待」——
    等不等待是宿主语义（SDK 嵌进别人进程里不该自己起等待循环）。
    """

    root_key: str
    limits: SpawnLimits
    depth: int = 0
    active: int = 0
    _cond: threading.Condition = field(default_factory=threading.Condition, repr=False)
    tracker: BudgetTracker = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.tracker = BudgetTracker(budget=self.limits.to_budget())
        self.tracker.start()

    # ── 计数读取 ────────────────────────────────────────────────────────────
    @property
    def children_total(self) -> int:
        return self.tracker.children_spawned

    @property
    def tokens_used(self) -> int:
        return self.tracker.tokens_used

    @property
    def cost_used(self) -> float:
        return self.tracker.cost_used

    @property
    def tool_calls_used(self) -> int:
        return self.tracker.tool_calls

    # ── 判定 ───────────────────────────────────────────────────────────────
    def check_budget_locked(self) -> None:
        """预算 / 截止不准入即抛 :class:`SpawnLimitError`（调用方持锁）。"""
        reason = self.tracker.exhausted()
        if reason:
            raise SpawnLimitError(f"spawn {reason}", limit_of(reason))

    def acquire(self, *, depth: int) -> None:
        """派生一个子 Agent 前调用；超限抛 :class:`SpawnLimitError`。

        - 深度由调用方传入：tracker 不知道调用栈有多深，只有调用方知道；
        - 并发槽位满时**阻塞等待**（直到有 :meth:`release` 或到达 deadline）。
        """
        lim = self.limits
        with self._cond:
            if lim.max_depth is not None and depth >= lim.max_depth:
                raise SpawnLimitError(f"spawn 深度超限 ({depth}/{lim.max_depth})", "max_depth")
            self.check_budget_locked()

            if lim.max_concurrency is not None:
                deadline = lim.deadline_ts or None
                while self.active >= lim.max_concurrency:
                    if deadline is not None:
                        remaining = deadline - time.time()
                        if remaining <= 0:
                            raise SpawnLimitError("等待并发槽位超时（deadline）", "deadline")
                        self._cond.wait(timeout=remaining)
                    else:
                        self._cond.wait(timeout=1.0)
                    # 被唤醒后再复核预算/截止
                    self.check_budget_locked()

            self.tracker.add_child()
            self.active += 1
            self.tracker.track_concurrency(self.active)
            self.depth = max(self.depth, depth)

    def release(self) -> None:
        """子 Agent 结束（成功 / 失败 / 取消）后释放并发槽位。"""
        with self._cond:
            self.active = max(0, self.active - 1)
            self._cond.notify_all()

    def record_usage(self, *, tokens: int = 0, cost: float = 0.0, tool_calls: int = 0) -> None:
        """累加子执行的用量（供预算判定）。"""
        with self._cond:
            if tokens:
                self.tracker.add_tokens(int(tokens))
            if cost:
                self.tracker.add_cost(float(cost))
            for _ in range(int(tool_calls or 0)):
                self.tracker.add_tool_call()


class SpawnRegistry:
    """派生状态注册表（按「根执行键」索引）。

    SDK 只给**类型**，不持进程级单例：一个进程里可能跑多个 app / 多份配置，
    单例放哪儿由宿主决定（宿主见 ``server.agents.spawn_guard.get_spawn_registry``）。
    """

    def __init__(self) -> None:
        self._states: Dict[str, SpawnState] = {}
        self._lock = threading.Lock()

    def get_or_create(self, root_key: str, *, limits: SpawnLimits | None = None) -> SpawnState:
        with self._lock:
            state = self._states.get(root_key)
            if state is None:
                if limits is None:
                    raise ValueError(
                        "limits 不能为空：SDK 不知道宿主的限额来源（环境变量 / 配置），"
                        "首次创建必须由调用方给出"
                    )
                state = SpawnState(root_key=root_key, limits=limits)
                self._states[root_key] = state
            return state

    def get(self, root_key: str) -> SpawnState | None:
        with self._lock:
            return self._states.get(root_key)

    def discard(self, root_key: str) -> None:
        with self._lock:
            self._states.pop(root_key, None)


def root_key_for(config_or_session: str | Mapping[str, Any] | None) -> str:
    """从 RunnableConfig / session_id 推导根执行键。

    优先用根执行 id（``_spawn_root_key``），否则用 trace_id / thread_id，保证
    **同一次对话的整条委派链共享同一个 SpawnState**（否则「最多 16 个子」会按层
    各算一次，形同虚设）。
    """
    if isinstance(config_or_session, str):
        return config_or_session
    cfg = (
        (config_or_session or {}).get("configurable", {})
        if isinstance(config_or_session, Mapping)
        else {}
    )
    return (
        cfg.get("_spawn_root_key")
        or cfg.get("trace_id")
        or cfg.get("thread_id")
        or "global"
    )
