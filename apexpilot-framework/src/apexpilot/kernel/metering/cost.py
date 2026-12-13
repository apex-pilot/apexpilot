"""成本模型：拆解、记录、聚合。

`models.py` 管「用量事实」（``UsageEvent`` 不可变、``UsageTotal`` 可加），本模块管
**钱**：一次调用花了多少、拆成哪三类、按维度谁最贵。两者分开是因为：

- 用量事实要进审计，字段固定、不可变；
- 成本口径会随商业策略演化（平台成本怎么摊、向用户收多少），要能改。

## 价表不在这里

``cost_of_tokens`` 只做**纯算术**（token × 单价 → USD），单价由调用方传入。理由：价表是
**部署事实**（哪家供应商、什么折扣、什么时候调价），放进内核会让「升级 SDK 就要跟着
改价」。宿主把自己的价表（``utils/pricing.py``）读出来，调这个函数算钱。

## 三类成本的定义

======  ====================  ==============================================
字段    含义                    谁定
======  ====================  ==============================================
provider_cost  付给模型/服务商    供应商价目表
platform_cost  平台基础设施        宿主的摊销口径（计算/存储/带宽）
user_price     向用户收取          商业定价
======  ====================  ==============================================

三者分开之后，``margin`` 才有意义（``user_price - provider_cost - platform_cost``）。
合成一个 ``cost`` 字段的话，「毛利」永远算不出来，只剩一个没人解释得清的总额。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

__all__ = (
    "AGGREGATION_DIMENSIONS",
    "CostBreakdown",
    "UsageAggregator",
    "UsageRecord",
    "cost_of_tokens",
)


def cost_of_tokens(
    prompt_tokens: int,
    completion_tokens: int,
    prompt_price: float,
    completion_price: float,
) -> float:
    """token 数 × 单价（USD / 1K）→ provider 成本。

    保留 6 位小数：单次调用的成本常在 1e-4 量级，4 位会把差异抹平；金额本身到分就够，
    6 位只是为了让「按模型聚合」时的舍入不至于吃掉小模型的开销。
    """
    return round(
        int(prompt_tokens) / 1000 * float(prompt_price)
        + int(completion_tokens) / 1000 * float(completion_price),
        6,
    )


@dataclass
class CostBreakdown:
    """三类成本拆解。"""

    provider_cost: float = 0.0
    """付给模型/服务商。"""

    platform_cost: float = 0.0
    """平台基础设施（计算/存储/带宽）。"""

    user_price: float = 0.0
    """向用户收取。"""

    @property
    def margin(self) -> float:
        """毛利 = 向用户收的 − 付出去的 − 自己摊的。"""
        return self.user_price - self.provider_cost - self.platform_cost

    @property
    def total(self) -> float:
        """平台视角的总成本（不含定价部分）。"""
        return self.provider_cost + self.platform_cost

    def to_dict(self) -> dict[str, float]:
        return {
            "provider_cost": round(self.provider_cost, 6),
            "platform_cost": round(self.platform_cost, 6),
            "user_price": round(self.user_price, 6),
            "margin": round(self.margin, 6),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CostBreakdown":
        return cls(
            provider_cost=float(raw.get("provider_cost") or 0.0),
            platform_cost=float(raw.get("platform_cost") or 0.0),
            user_price=float(raw.get("user_price") or 0.0),
        )


#: 可聚合维度。名字即 :class:`UsageRecord` 上的字段名，聚合时直接 ``getattr``。不限定
#: 取值集合的写法（如「按 tags 聚合」）留给宿主自己实现：内核只保证这几个通用维度可用。
AGGREGATION_DIMENSIONS = ("user", "agent", "model", "project", "provider", "tenant")


@dataclass
class UsageRecord:
    """一条成本记录（可序列化、可聚合）。

    与 ``UsageEvent`` 的区别：这个带钱和归属（谁花的、哪个项目花的），是**计费口径**；
    ``UsageEvent`` 是**审计口径**（只记发生了什么、花了多少 token）。
    """

    tenant: str = "default"
    user: str = ""
    project: str = ""
    """project / application / workflow 标识。"""
    execution: str = ""
    """execution_id（关联统一 Execution）。"""
    agent: str = ""
    provider: str = ""
    model: str = ""
    tokens: dict = field(default_factory=lambda: {"prompt": 0, "completion": 0})
    duration_ms: float = 0.0
    cost: CostBreakdown = field(default_factory=CostBreakdown)
    kind: str = "llm"
    """llm / tool / generation / sandbox / workflow / agent。"""

    calls: int = 1
    """调用次数。聚合时按它累加而不是「一条记录算一次」——明细行常把多次重试
    合并成一行（token 已相加），把行数当调用次数会低估调用量。"""

    @property
    def total_tokens(self) -> int:
        return int(self.tokens.get("prompt", 0) or 0) + int(self.tokens.get("completion", 0) or 0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenant": self.tenant,
            "user": self.user,
            "project": self.project,
            "execution": self.execution,
            "agent": self.agent,
            "provider": self.provider,
            "model": self.model,
            "tokens": dict(self.tokens),
            "total_tokens": self.total_tokens,
            "duration_ms": self.duration_ms,
            "cost": self.cost.to_dict(),
            "kind": self.kind,
            "calls": self.calls,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "UsageRecord":
        return cls(
            tenant=raw.get("tenant", "default"),
            user=raw.get("user", ""),
            project=raw.get("project", ""),
            execution=raw.get("execution", ""),
            agent=raw.get("agent", ""),
            provider=raw.get("provider", ""),
            model=raw.get("model", ""),
            tokens=dict(raw.get("tokens") or {"prompt": 0, "completion": 0}),
            duration_ms=float(raw.get("duration_ms") or 0.0),
            cost=CostBreakdown.from_dict(raw.get("cost") or {}),
            kind=raw.get("kind", "llm"),
            calls=int(raw.get("calls") or 1),
        )


class UsageAggregator:
    """成本聚合器：回答「哪个用户 / Agent / 模型 / 项目最贵」。

    只做内存聚合，不落库——落库是宿主的仓储层（按租户/日期分表、加索引）。把存储留在
    外面，同一个聚合器才能既算「最近 7 天」也算「这一次运行」。
    """

    def __init__(self) -> None:
        self._records: list[UsageRecord] = []

    def record(self, item: UsageRecord) -> None:
        self._records.append(item)

    def records(self) -> list[UsageRecord]:
        return list(self._records)

    def top(self, dim: str, n: int = 10) -> list[dict[str, Any]]:
        """按维度聚合成本，降序返回 top n。

        ``dim`` 取 :data:`AGGREGATION_DIMENSIONS` 之一；未知维度直接报错——静默返回空
        列表的话，调用方会以为「没有开销」，而不是「维度写错了」。
        """
        if dim not in AGGREGATION_DIMENSIONS:
            raise ValueError(
                f"未知聚合维度: {dim}（可用：{'/'.join(AGGREGATION_DIMENSIONS)}）"
            )
        buckets: dict[str, dict[str, Any]] = {}
        for item in self._records:
            key = str(getattr(item, dim) or "unknown")
            bucket = buckets.setdefault(key, {"calls": 0, "tokens": 0, "cost": 0.0})
            bucket["calls"] += max(int(item.calls or 1), 1)
            bucket["tokens"] += item.total_tokens
            # 平台总成本（provider + platform）：这是「这套东西花了我多少钱」
            bucket["cost"] += item.cost.total
        rows = [{"dim": dim, "key": key, **bucket} for key, bucket in buckets.items()]
        rows.sort(key=lambda row: row["cost"], reverse=True)
        return rows[:n]

    def totals(self) -> dict[str, Any]:
        """全量合计（三类成本 + 毛利 + 调用次数）。"""
        provider = sum(item.cost.provider_cost for item in self._records)
        platform = sum(item.cost.platform_cost for item in self._records)
        price = sum(item.cost.user_price for item in self._records)
        return {
            "record_count": len(self._records),
            "calls": sum(max(int(item.calls or 1), 1) for item in self._records),
            "total_tokens": sum(item.total_tokens for item in self._records),
            "provider_cost": round(provider, 6),
            "platform_cost": round(platform, 6),
            "user_price": round(price, 6),
            "margin": round(price - provider - platform, 6),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "records": [item.to_dict() for item in self._records],
            "totals": self.totals(),
        }
