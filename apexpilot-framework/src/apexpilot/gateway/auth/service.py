"""认证网关：唯一入口（W-1）。

顺序是有讲究的（ADR-008：Identity 在限流/租户/计量之前）：

1. 没带凭证 → **按 IP 限流**再报错。否则匿名请求可以直接把验签 CPU 打满
2. 验签 → 拿到身份
3. 按 **``sub``** 限流。键取身份而不是凭证，刷新 token 不能重置额度
4. 验签失败也走 IP 限流：那是爆破的特征，不限制等于开放离线猜解
"""

from __future__ import annotations

from collections.abc import Callable

from ...kernel import Principal
from .errors import AuthError, InsufficientScopeError, MissingCredentialError
from .ratelimit import RateLimit, RateLimiter
from .token import Claims, TokenVerifier

__all__ = ("AuthGateway",)


def _anonymous_ip_key(ip: str) -> str:
    return f"ip:{ip or 'unknown'}"


def _subject_key(subject: str) -> str:
    return f"sub:{subject}"


class AuthGateway:
    """凭证 → 身份。其他网关从这里拿 ``Principal``，不自己解析 token。"""

    __slots__ = ("_limiter", "_verifier")

    def __init__(
        self,
        verifier: TokenVerifier,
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
            RateLimiter(rate_limit, clock=clock) if rate_limit is not None else None
        )

    # ------------------------------------------------------------------ 主入口
    def authenticate(self, token: str | None, *, ip: str = "") -> Principal:
        """校验凭证并返回身份。失败抛 :class:`AuthError` 子类。"""
        return self.authenticate_claims(token, ip=ip)[1]

    def authenticate_claims(
        self, token: str | None, *, ip: str = ""
    ) -> tuple[Claims, Principal]:
        """同 :meth:`authenticate`，但把验签得到的 ``Claims`` 一并返回。

        给「校验时顺带解析出宿主对象」的调用方：宿主可以把 ``User`` 之类挂在 ``Claims``
        的派生类型上（后者是 frozen dataclass，子类加字段即可），拿到 ``Claims`` 就等于
        拿到了它，不必为了取用户对象再验一次——再验一次就是又一次查库。
        """
        if not token or not str(token).strip():
            self._enforce(_anonymous_ip_key(ip))
            raise MissingCredentialError("请求未携带凭证")

        try:
            claims = self._verifier.verify(str(token).strip())
        except AuthError:
            # 验签失败按 IP 计：这是爆破的典型特征，不限制等于开放离线猜解
            self._enforce(_anonymous_ip_key(ip))
            raise

        # Claims 与 Principal 字段名一致，这里是纯拷贝，不需要做字段名转换
        principal = Principal(
            subject_id=claims.subject_id,
            tenant_id=claims.tenant_id,
            scopes=claims.scopes,
        )
        self._enforce(_subject_key(principal.subject_id))
        return claims, principal

    def authenticate_optional(self, token: str | None, *, ip: str = "") -> Principal:
        """没有凭证时返回匿名身份，而不是报错。

        给「不登录也能用，但额度更少」的场景。注意：匿名仍然要过 IP 限流。
        """
        if not token or not str(token).strip():
            self._enforce(_anonymous_ip_key(ip))
            return Principal(subject_id=f"anonymous:{ip or 'unknown'}", is_anonymous=True)
        return self.authenticate(token, ip=ip)

    # ------------------------------------------------------------------ 授权
    @staticmethod
    def require_scope(principal: Principal, scope: str) -> None:
        """缺 scope 抛 :class:`InsufficientScopeError`。

        匿名身份直接拒：让它走到 scope 判定里，规则会写成「匿名可以访问 X」这种
        迟早出事的形式。
        """
        if principal.is_anonymous:
            raise InsufficientScopeError(scope, tuple(sorted(principal.scopes)))
        if not principal.has_scope(scope):
            raise InsufficientScopeError(scope, tuple(sorted(principal.scopes)))

    # ------------------------------------------------------------------ 观测
    @property
    def limiter(self) -> RateLimiter | None:
        return self._limiter

    def rate_key(self, principal: Principal | None, *, ip: str = "") -> str:
        """限流键。**永远优先用 sub**——用凭证做键等于刷新即绕过。"""
        if principal is not None and not principal.is_anonymous:
            return _subject_key(principal.subject_id)
        return _anonymous_ip_key(ip)

    def _enforce(self, key: str) -> None:
        if self._limiter is not None:
            self._limiter.allow(key)

    def __repr__(self) -> str:
        return (
            f"AuthGateway(verifier={type(self._verifier).__name__}, "
            f"rate_limit={'on' if self._limiter is not None else 'off'})"
        )

