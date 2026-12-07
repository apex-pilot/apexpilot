"""``RateLimit`` / ``RateLimiter`` 的兼容入口。

实现已经搬到 :mod:`apexpilot.gateway.ratelimit`（那里才有分路由规则与可替换存储）。
本模块保留两个理由：

1. 既有代码与测试按 ``from apexpilot.gateway.auth import RateLimiter`` 使用；
2. ``adapters/http/middleware.py`` 从 ``...gateway.auth.ratelimit`` 取
   :class:`RateLimitedError`，路径变了会连带改动适配层。

**新代码请直接用** ``apexpilot.gateway.ratelimit``。
"""

from __future__ import annotations

from ..ratelimit.models import RateLimit
from ..ratelimit.service import RateLimiter
from .errors import RateLimitedError

__all__ = ("RateLimit", "RateLimitedError", "RateLimiter")
