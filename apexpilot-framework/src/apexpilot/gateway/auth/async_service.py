"""认证网关（异步）：凭证 → 身份，判定顺序与同步版逐条一致。

为什么要有一份异步的：宿主的令牌校验几乎不止验签——还要查会话是否被撤销、用户是否
被禁用、角色是否变更，都是数据库往返。同步接口在异步框架里只能靠线程池或阻塞事件循环
绕过，而校验发生在每个请求的入口，堵在这里等于全站排队。

顺序照抄 ADR-008（Identity 在限流之前，且**失败也限流**）：

1. 没带凭证 → 先按 IP 限流，再报错（否则匿名请求可以把验签 CPU 打满）
2. 验签 → 拿身份
3. 按 ``sub`` 限流（键取身份而不是凭证，刷新 token 不能重置额度）
4. 验签失败同样走 IP 限流（爆破特征）
"""

from __future__ import annotations

from collections.abc import Callable

from ...kernel import Principal
from ..ratelimit.async_service import AsyncRateLimitService
from ..ratelimit.models import RateLimit
from ..ratelimit.service import _rate_limited
from .errors import AuthError, InsufficientScopeError, MissingCredentialError
from .token import AsyncTokenVerifier, Claims

__all__ = ("AsyncAuthGateway",)


def _anonymous_ip_key(ip: str) -> str:
    return f"ip:{ip or 'unknown'}"


def _subject_key(subject: str) -> str:
    return f"sub:{subject}"


class AsyncAuthGateway:
    """凭证 → 身份（异步）。其他网关从这里拿 ``Principal``，不自己解析 token。"""

    __slots__ = ("_limiter", "_verifier")

    def __init__(
        self,
        verifier: AsyncTokenVerifier,
        *,
        rate_limit: RateLimit | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if verifier is None or not callable(getattr(verifier, "verify", None)):
            raise TypeError(
                "verifier 必须实现 verify(token) -> Claims；没有它网关无法确定任何身份"
            )
        self._verifier = verifier
        self._limiter = (
            AsyncRateLimitService(default=rate_limit, clock=clock)
            if rate_limit is not None
            else None
        )

    # ------------------------------------------------------------------ 主入口
    async def authenticate(self, token: str | None, *, ip: str = "") -> Principal:
        """校验凭证并返回身份。失败抛 :class:`AuthError` 子类。"""
        return (await self.authenticate_claims(token, ip=ip))[1]

    async def authenticate_claims(
        self, token: str | None, *, ip: str = ""
    ) -> tuple[Claims, Principal]:
        """同 :meth:`authenticate`，但把验签得到的 ``Claims`` 一并返回。

        宿主的校验器可以返回 ``Claims`` 的派生类型（frozen dataclass 加字段），把查库
        解析出的用户对象挂在上面；调用方拿 ``Claims`` 就能取到它，不必再验一次。
        """
        if not token or not str(token).strip():
            await self._enforce(_anonymous_ip_key(ip))
            raise MissingCredentialError("请求未携带凭证")

        try:
            claims = await self._verifier.verify(str(token).strip())
        except AuthError:
            # 验签失败按 IP 计：这是爆破的典型特征，不限制等于开放离线猜解
            await self._enforce(_anonymous_ip_key(ip))
            raise

        # Claims 与 Principal 字段名一致，这里是纯拷贝
        principal = Principal(
            subject_id=claims.subject_id,
            tenant_id=claims.tenant_id,
            scopes=claims.scopes,
        )
        await self._enforce(_subject_key(principal.subject_id))
        return claims, principal

    async def authenticate_optional(self, token: str | None, *, ip: str = "") -> Principal:
        """没有凭证时返回匿名身份，而不是报错。匿名仍然要过 IP 限流。"""
        if not token or not str(token).strip():
            await self._enforce(_anonymous_ip_key(ip))
            return Principal(subject_id=f"anonymous:{ip or 'unknown'}", is_anonymous=True)
        return await self.authenticate(token, ip=ip)

    # ------------------------------------------------------------------ 授权
    @staticmethod
    def require_scope(principal: Principal, scope: str) -> None:
        """缺 scope 抛 :class:`InsufficientScopeError`。匿名身份直接拒。"""
        if principal.is_anonymous:
            raise InsufficientScopeError(scope, tuple(sorted(principal.scopes)))
        if not principal.has_scope(scope):
            raise InsufficientScopeError(scope, tuple(sorted(principal.scopes)))

    # ------------------------------------------------------------------ 观测
    @property
    def limiter(self) -> AsyncRateLimitService | None:
        return self._limiter

    def rate_key(self, principal: Principal | None, *, ip: str = "") -> str:
        """限流键。**永远优先用 sub**——用凭证做键等于刷新即绕过。"""
        if principal is not None and not principal.is_anonymous:
            return _subject_key(principal.subject_id)
        return _anonymous_ip_key(ip)

    async def _enforce(self, key: str) -> None:
        if self._limiter is None:
            return
        decision = await self._limiter.consume(key)
        if not decision.allowed:
            raise _rate_limited(decision.key, decision.retry_after)

    def __repr__(self) -> str:
        return (
            f"AsyncAuthGateway(verifier={type(self._verifier).__name__}, "
            f"rate_limit={'on' if self._limiter is not None else 'off'})"
        )
