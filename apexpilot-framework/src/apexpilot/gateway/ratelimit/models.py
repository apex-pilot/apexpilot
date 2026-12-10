"""限流的数据模型：额度参数、分路由规则、决策结果。

三个对象刻意分开，因为它们的变更频率差得远：

- :class:`RateLimit` 是**物理参数**（容量、补充速率），调它要重新压测；
- :class:`RateRule` 是**策略**（哪类路由用哪个额度、按什么键算），运营会经常动；
- :class:`RateDecision` 是**一次判定的结果**，只读，可以直接塞进响应头或审计日志。

把它们合成一个「配置对象」的后果是：运营改一条规则，要连带解释一整套物理参数。
"""

from __future__ import annotations

from dataclasses import dataclass, field

__all__ = ("RateDecision", "RateLimit", "RateRule", "RateStats", "RuleKey")

#: 键的取法。``tenant`` 缺租户时退化为身份键——见 :meth:`RateLimitService.key_for`。
RuleKey = str


@dataclass(frozen=True)
class RateLimit:
    """令牌桶参数。"""

    capacity: int = 60
    """桶容量：允许的突发量。"""

    refill_per_second: float = 1.0
    """稳态速率。``capacity / refill_per_second`` 即一次突发耗尽后的恢复时长。"""

    def __post_init__(self) -> None:
        if self.capacity < 1:
            raise ValueError(f"capacity 至少为 1，当前为 {self.capacity!r}")
        if self.refill_per_second <= 0:
            raise ValueError(f"refill_per_second 必须为正数，当前为 {self.refill_per_second!r}")

    @property
    def full_recovery_seconds(self) -> float:
        """桶从空到满要多久。给管理端展示，也用来解释「为什么重试没用」。"""
        return self.capacity / self.refill_per_second


@dataclass(frozen=True)
class RateRule:
    """一条限流规则。

    ``routes`` 是**路径前缀**匹配，最长前缀胜出（``/api/admin`` 比 ``/api`` 更具体）。
    前缀而不是正则：正则写错时是「静默不生效」，前缀写错是「明确匹配不到」——
    后者在管理端一眼能看出来。
    """

    name: str
    limit: RateLimit
    cost: float = 1.0
    """单次调用消耗的令牌数。昂贵接口（如触发模型调用）设大于 1，比另开一套桶简单。"""

    key: RuleKey = "principal"
    """``principal`` / ``tenant`` / ``ip`` / ``route``。"""

    routes: tuple[str, ...] = ()
    """空表示「兜底规则」，只在没有更具体规则时使用。"""

    methods: tuple[str, ...] = ()
    """命中哪些 HTTP 方法；空 = 任意方法。

    同一路径按方法给不同额度是常态：``GET /api/projects/`` 是高频轮询该豁免，
    ``DELETE /api/projects/{id}`` 是重写操作不能跟着豁免——纯前缀规则会把两者一起放行。
    在 SDK 里声明比让宿主去拼路由字符串（``"GET /api/x"``）可靠：后者一旦忘了拼，
    豁免就悄悄覆盖到写操作上。
    """

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("RateRule.name 必须是非空字符串")
        if self.key not in ("principal", "tenant", "ip", "route"):
            raise ValueError(
                f"RateRule.key 只能是 principal/tenant/ip/route，当前为 {self.key!r}"
            )
        if self.cost <= 0:
            raise ValueError(f"RateRule.cost 必须为正数，当前为 {self.cost!r}")
        for route in self.routes:
            if not route.startswith("/"):
                raise ValueError(f"RateRule.routes 里的路径必须以 / 开头，当前为 {route!r}")
        for name in self.methods:
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"RateRule.methods 里必须是非空方法名，当前含 {name!r}")
        # 归一成大写：宿主写 "get" 或 "Get" 都该命中
        object.__setattr__(self, "methods", tuple(n.strip().upper() for n in self.methods))

    def matches(self, route: str, method: str = "") -> bool:
        """``/api`` 匹配 ``/api`` 与 ``/api/x``，不匹配 ``/apiv2``。

        这条边界必须显式判断：``str.startswith("/api")`` 会把 ``/apiv2`` 也算进来，
        于是「给 /api 单独限流」会意外挟持整个 /apiv2 命名空间。

        ``method`` 留空表示「不判方法」——调用方没给方法时，按方法限定的规则**不命中**
        （退到更宽的规则），而不是无条件命中：豁免类规则若在缺方法时就放行，
        等于把 DELETE 也一起豁免了。
        """
        if self.methods and (method or "").strip().upper() not in self.methods:
            return False
        if not self.routes:
            return False
        for prefix in self.routes:
            if route == prefix or route.startswith(prefix.rstrip("/") + "/"):
                return True
        return False

    @property
    def specificity(self) -> int:
        """最长前缀长度，用于排序。兜底规则是 0，永远排在最后。"""
        return max((len(route) for route in self.routes), default=0)


@dataclass(frozen=True)
class RateDecision:
    """一次限流判定的结果。不可变，可以直接进响应头、审计与面板。"""

    allowed: bool
    key: str
    rule: str
    remaining: float
    retry_after: float = 0.0
    capacity: int = 0

    def headers(self) -> dict[str, str]:
        """标准限流响应头。客户端据此做退避，比让它盲试友好得多。"""
        headers = {
            "x-ratelimit-limit": str(self.capacity),
            "x-ratelimit-remaining": str(int(self.remaining)),
            "x-ratelimit-rule": self.rule,
        }
        if not self.allowed:
            headers["retry-after"] = f"{self.retry_after:.2f}"
        return headers


@dataclass
class RateStats:
    """计数快照。给管理端与试验台用，不参与判定。"""

    allowed: int = 0
    denied: int = 0
    buckets: int = 0
    rules: tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "denied": self.denied,
            "buckets": self.buckets,
            "rules": list(self.rules),
        }
