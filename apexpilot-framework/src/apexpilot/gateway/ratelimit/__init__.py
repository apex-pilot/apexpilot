"""限流接入层：令牌桶 + 多规则 + 可替换的计数存储。

与 ``gateway.auth.ratelimit`` 的关系：**实现搬到这里，老路径保留为别名**。
搬家的理由不是「分层好看」，而是限流本身有三件事和认证无关：

- **规则要能按路由分级**。登录接口与读接口的额度差一个数量级，把规则绑在
  ``AuthGateway`` 上，就等于每次调额度都要动认证配置；
- **计数要能换存储**。单机内存桶在多实例部署下等于把额度乘以副本数；
  换 Redis 是实现替换，不该改调用方（``BucketStore`` 就是那个缝）；
- **决策要能观测**。放行/拒绝/剩余额度要能被管理端读到，否则「额度为什么突然没了」
  只能靠猜。

键的纪律沿用原实现且不变：**永远优先取身份 ``sub``**，没有身份才退化为 IP。
用凭证做键等于刷新一次 token 就重置额度（架构 §6.3 点名的历史缺陷）。

存储与判定各有同步、异步两份：宿主用 ``redis.asyncio`` 这类异步客户端时走
:class:`AsyncBucketStore` + :class:`AsyncRateLimitService`，否则在事件循环里发同步
请求会把整个循环堵住（而限流正处在每个请求的入口）。规则选择与键计算两份共用
同一实现，不会给出两种答案。
"""

from __future__ import annotations

from .async_service import AsyncRateLimitService
from .async_stores import AsyncBucketStore, AsyncMemoryBucketStore
from .models import RateDecision, RateLimit, RateRule, RateStats
from .service import RateLimiter, RateLimitService
from .stores import BucketStore, MemoryBucketStore

__all__ = (
    "AsyncBucketStore",
    "AsyncMemoryBucketStore",
    "AsyncRateLimitService",
    "BucketStore",
    "MemoryBucketStore",
    "RateDecision",
    "RateLimit",
    "RateLimitService",
    "RateLimiter",
    "RateRule",
    "RateStats",
)
