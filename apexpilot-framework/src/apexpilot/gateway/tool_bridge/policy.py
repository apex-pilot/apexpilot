"""能调什么：白名单式策略。

**默认拒绝**是有意的：白名单为空时任何请求都不放行。配置漏填的后果是「调不通」，
而不是「打穿了内网」——故障方向必须选安全的那边。

域名做**精确匹配**，不支持通配、不匹配子域名后缀。``*.example.com`` 这类写法在
SSRF 场景下经常被 ``evil-example.com.attacker.net`` 绕过，而精确匹配没有这个问题。
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse

from .errors import BridgePolicyError

__all__ = ("BridgePolicy",)

#: 可以安全重试的方法——按 HTTP 语义幂等。POST/PATCH 重试可能造成重复下单。
_SAFE_METHODS = frozenset({"GET", "HEAD", "PUT", "DELETE", "OPTIONS"})

_KNOWN_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


@dataclass(frozen=True)
class BridgePolicy:
    """出站请求的放行规则与流量参数。"""

    allowed_hosts: tuple[str, ...] = ()
    """允许的主机。空元组 = 全部拒绝。"""

    allowed_methods: tuple[str, ...] = ("GET", "HEAD")
    """允许的方法。默认只放读——写操作应当由配置显式开启。"""

    max_timeout: float = 30.0
    """超时上限。每个工具声明的 timeout 会被裁剪到这个值以内。"""

    max_response_bytes: int = 1_000_000
    """响应体上限。防止一个 2GB 的接口把内存打满。"""

    max_retries: int = 2
    """重试次数（不含首次）。仅对幂等方法 + 5xx/网络错误生效。"""

    def __post_init__(self) -> None:
        methods = tuple(item.strip().upper() for item in self.allowed_methods)
        unknown = [item for item in methods if item not in _KNOWN_METHODS]
        if unknown:
            raise ValueError(f"未知的 HTTP 方法：{unknown}")
        object.__setattr__(self, "allowed_methods", methods)

        hosts = tuple(item.strip().lower() for item in self.allowed_hosts if item.strip())
        object.__setattr__(self, "allowed_hosts", hosts)

        if self.max_timeout <= 0:
            raise ValueError(f"max_timeout 必须为正数，当前为 {self.max_timeout!r}")
        if self.max_response_bytes <= 0:
            raise ValueError(f"max_response_bytes 必须为正数，当前为 {self.max_response_bytes!r}")
        if self.max_retries < 0:
            raise ValueError(f"max_retries 不能为负，当前为 {self.max_retries!r}")

    def check(self, *, tool_id: str, method: str, url: str) -> None:
        """放行判定。必须在任何网络动作之前调用——被拒绝的请求不该产生出站流量。"""
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            raise BridgePolicyError(
                f"只支持 http/https，当前是 {parsed.scheme!r}", tool_id=tool_id
            )

        host = (parsed.hostname or "").lower()
        if not host:
            raise BridgePolicyError(f"URL 里没有主机名：{url}", tool_id=tool_id)
        if not self.allowed_hosts:
            raise BridgePolicyError(
                "允许的主机白名单为空，所有出站请求都被拒绝（这是默认值，请显式配置）",
                tool_id=tool_id,
            )
        if host not in self.allowed_hosts:
            raise BridgePolicyError(
                f"主机 {host!r} 不在白名单 {list(self.allowed_hosts)} 中", tool_id=tool_id
            )

        upper = method.strip().upper()
        if upper not in self.allowed_methods:
            raise BridgePolicyError(
                f"方法 {upper} 不在白名单 {list(self.allowed_methods)} 中", tool_id=tool_id
            )

    def effective_timeout(self, requested: float | None) -> float:
        """取小值。工具声明的超时再大也不能突破策略上限。"""
        if requested is None:
            return self.max_timeout
        return min(float(requested), self.max_timeout)

    @staticmethod
    def is_retryable(method: str) -> bool:
        """按 HTTP 方法判定幂等性。POST/PATCH 不重试——重复下单比失败更糟。"""
        return method.strip().upper() in _SAFE_METHODS
