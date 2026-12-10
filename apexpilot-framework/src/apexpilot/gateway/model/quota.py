"""配额：限额定义、授予策略、用量账本。

三个概念刻意分开：

- ``QuotaLimit`` 是**一条限额**（多少 token、多久重置一次）；
- ``QuotaGrant`` 是**某主体当前的限额集合**（可以同时有多条，任一超限即拒）；
- ``QuotaLedger`` 是**已用量的存放处**（SPI，宿主可换 Redis/数据库）。

为什么「每日 10 万 + 终身 100 万」不做成两套机制：它们是同一件事的两次实例化。
一个 grant 里放两条 limit（``window_seconds=86400`` 与 ``window_seconds=None``）
同时生效，比"窗口配额模块 + 累计配额模块"少一整条代码路径，也不会出现两条路
径判据不一致。裁决时用户明确要求两种口径都要，这个形状正好统一表达。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Deque, Dict, Iterable, Optional, Protocol, Tuple, runtime_checkable

from ...agentkit.model import Usage
from ...kernel.policy import Principal
from .errors import QuotaExceededError

__all__ = (
    "MemoryQuotaLedger",
    "check_quota",
    "record_usage",
    "QuotaGrant",
    "QuotaLedger",
    "QuotaLimit",
    "QuotaPolicy",
    "StaticQuotaPolicy",
    "grant_with",
)


@dataclass(frozen=True)
class QuotaLimit:
    """一条限额。

    ``window_seconds`` 为 ``None`` 表示**累计**（永不重置）；给正数表示滑动窗口。
    同一主体的多条 limit 按 ``name`` 区分账本桶，名字必须唯一。
    """

    name: str
    tokens: int
    window_seconds: Optional[float] = None

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("QuotaLimit.name 不能为空：账本靠它区分不同口径的用量")
        if self.tokens < 0:
            raise ValueError(f"QuotaLimit.tokens 不能为负，当前为 {self.tokens}")
        if self.window_seconds is not None and self.window_seconds <= 0:
            raise ValueError(
                f"window_seconds 必须为正数或 None（表示累计），当前为 {self.window_seconds}"
            )

    @property
    def is_cumulative(self) -> bool:
        return self.window_seconds is None


@dataclass(frozen=True)
class QuotaGrant:
    """某主体当前的限额集合。为空表示不限制（只计量不拦截）。"""

    limits: Tuple[QuotaLimit, ...] = ()

    def __post_init__(self) -> None:
        seen = set()
        for limit in self.limits:
            if limit.name in seen:
                raise ValueError(
                    f"QuotaGrant 内 limit 名重复：{limit.name!r}。"
                    "同名会共用一个账本桶，两条不同阈值互相污染"
                )
            seen.add(limit.name)

    def __bool__(self) -> bool:
        return bool(self.limits)

    @property
    def names(self) -> Tuple[str, ...]:
        return tuple(limit.name for limit in self.limits)


@runtime_checkable
class QuotaPolicy(Protocol):
    """按身份给出限额。返回空 grant 表示该主体不受限。"""

    def grant_for(self, principal: Principal) -> QuotaGrant: ...


class StaticQuotaPolicy:
    """所有主体同一套限额。

    需要按租户/按用户分级时实现自己的 ``QuotaPolicy``（比如查配置表）。
    这里不给"按 tenant 分表"的默认实现，因为默认值一旦被当约定用，
    改起来就要兼容。
    """

    def __init__(self, grant: QuotaGrant) -> None:
        self._grant = grant

    def grant_for(self, principal: Principal) -> QuotaGrant:  # noqa: ARG002 协议要求签名一致
        return self._grant

    def __repr__(self) -> str:
        return f"StaticQuotaPolicy(limits={self._grant.names})"


@runtime_checkable
class QuotaLedger(Protocol):
    """用量账本。**必须同步**——流式生成器的 ``finally`` 里不能 await。"""

    def used(self, subject: str, limit: QuotaLimit, now: float) -> int: ...

    def record(self, subject: str, limit_name: str, tokens: int, now: float) -> None: ...


def check_quota(
    policy: Optional[QuotaPolicy],
    ledger: Optional[QuotaLedger],
    principal: Principal,
    *,
    now: float,
    subject: Optional[str] = None,
) -> None:
    """配额准入。没配策略或账本时什么都不做（默认不受限）。

    ``subject`` 是账本键，缺省取 ``principal.subject_id``。给「账要记在租户头上、
    但身份仍是用户」的部署留的口子：调用方显式传租户 ID 进来，判定与结算用同一个键，
    而 scope 检查、审计与计量里的身份不受影响。

    顺序上必须在**调用之前**：调用之后才知道用量，那时 token 已经花掉，检查也就没有意义。
    """
    if policy is None or ledger is None:
        return
    grant = policy.grant_for(principal)
    if not grant:
        return
    key = subject or principal.subject_id
    for limit in grant.limits:
        used = ledger.used(key, limit, now)
        if used >= limit.tokens:
            raise QuotaExceededError(
                f"主体 {key!r} 超出配额 {limit.name!r}："
                f"已用 {used} / 上限 {limit.tokens} token",
                limit_name=limit.name,
                # 累计口径永不恢复，给 retry_after 会诱导调用方白白重试
                retry_after=None if limit.is_cumulative else limit.window_seconds,
                used=used,
                limit_tokens=limit.tokens,
            )


def record_usage(
    policy: Optional[QuotaPolicy],
    ledger: Optional[QuotaLedger],
    principal: Principal,
    usage: Usage,
    *,
    now: float,
    subject: Optional[str] = None,
) -> None:
    """把一次调用的用量记进账本。**同步**——流式生成器的 ``finally`` 里不能 await。

    条件里没有「成功与否」：失败的调用只要报出了 usage 就照样记账。token 已经花掉、
    供应商也已经收费——不记的话配额会被「故意失败」刷穿。真正没花钱的场景自然就是 0。
    """
    if usage.total_tokens <= 0 or policy is None or ledger is None:
        return
    grant = policy.grant_for(principal)
    key = subject or principal.subject_id
    # 每档限额各记一条：不同 limit 是不同的账本桶，只记一档会让另一档失效
    for limit in grant.limits:
        ledger.record(key, limit.name, usage.total_tokens, now)


class MemoryQuotaLedger:
    """进程内账本。

    有界性：每个 ``(subject, limit_name)`` 桶是一个定长 deque，超长时最老的条目
    折进 ``_rolled``。窗口查询只看 deque 里没过期的；累计查询用
    ``_rolled + 全部条目``——所以累计口径不会随调用次数无限涨内存。

    跨进程不共享。多副本部署要换成 Redis/数据库实现，语义（同步、按 subject+limit
    分桶）不变。
    """

    def __init__(self, *, max_entries_per_bucket: int = 4096) -> None:
        if max_entries_per_bucket <= 0:
            raise ValueError("max_entries_per_bucket 必须为正数")
        self._max = max_entries_per_bucket
        self._buckets: Dict[Tuple[str, str], Deque[Tuple[float, int]]] = {}
        self._rolled: Dict[Tuple[str, str], int] = {}

    def record(self, subject: str, limit_name: str, tokens: int, now: float) -> None:
        if tokens <= 0:
            # 0 token 的调用（供应商没给 usage）不进账本：记 0 只是噪音，
            # 还会把 deque 填满，挤掉真正有用的记录。
            return
        key = (subject, limit_name)
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = deque(maxlen=self._max)
            self._buckets[key] = bucket
        elif len(bucket) >= self._max:
            # append 会挤掉最老的一条，先把它折进累计，否则累计口径会丢数据
            self._rolled[key] = self._rolled.get(key, 0) + bucket[0][1]
        bucket.append((now, tokens))

    def used(self, subject: str, limit: QuotaLimit, now: float) -> int:
        key = (subject, limit.name)
        bucket = self._buckets.get(key)
        if not bucket:
            return 0
        if limit.is_cumulative:
            return self._rolled.get(key, 0) + sum(tokens for _, tokens in bucket)
        cutoff = now - (limit.window_seconds or 0.0)
        total = 0
        # deque 按时间递增，从尾部往回累加，遇到过期就停
        for stamp, tokens in reversed(bucket):
            if stamp <= cutoff:
                break
            total += tokens
        return total

    def subjects(self) -> Tuple[str, ...]:
        """已记账的主体（调试与面板展示用）。"""
        return tuple(sorted({subject for subject, _ in self._buckets}))

    def __repr__(self) -> str:
        return f"MemoryQuotaLedger(buckets={len(self._buckets)}, max={self._max})"


def grant_with(*limits: "QuotaLimit | Iterable[QuotaLimit]") -> QuotaGrant:
    """便捷构造：``grant_with(QuotaLimit('daily', 1000, 86400), ...)``。

    接受单条或一组，省掉调用方手写 ``QuotaGrant((a, b))`` 的括号层。
    """
    collected: list[QuotaLimit] = []
    for item in limits:
        if isinstance(item, QuotaLimit):
            collected.append(item)
        else:
            collected.extend(item)
    return QuotaGrant(tuple(collected))
