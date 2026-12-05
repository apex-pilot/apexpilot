"""认证失败语义：每类失败有自己的代号。

与 ``gateway/tool_bridge`` 同理：错误代号是调用方能利用的唯一线索。
全压成一句「认证失败」的话，客户端不知道该重新登录（过期）还是换凭证（签名错），
运维也分不清「有人在爆破」和「前端时钟偏了」。
"""

from __future__ import annotations

__all__ = (
    "AuthError",
    "ExpiredTokenError",
    "InsufficientScopeError",
    "InvalidTokenError",
    "MissingCredentialError",
    "RateLimitedError",
)


class AuthError(Exception):
    """认证类错误基类。``str(exc)`` 固定形如 ``expired_token: 说明``。"""

    code = "auth"

    def __init__(self, message: str) -> None:
        super().__init__(f"{self.code}: {message}")


class MissingCredentialError(AuthError):
    """没带凭证。客户端应提示登录，而不是重试。"""

    code = "missing_credential"


class InvalidTokenError(AuthError):
    """凭证不合法：签名不对、格式坏、``alg`` 不被接受、尚未生效。"""

    code = "invalid_token"


class ExpiredTokenError(AuthError):
    """已过期。**单独一类**：客户端据此触发刷新，而签名错则该直接报错。"""

    code = "expired_token"


class InsufficientScopeError(AuthError):
    """身份合法但缺权限。不是认证问题，是授权问题。"""

    code = "forbidden"

    def __init__(self, required: str, held: tuple[str, ...] = ()) -> None:
        super().__init__(f"缺少所需 scope {required!r}（已有：{list(held) or '无'}）")
        self.required = required
        self.held = held


class RateLimitedError(AuthError):
    """请求太频。带 ``retry_after``，否则客户端只能盲目重试。"""

    code = "rate_limited"

    def __init__(self, key: str, retry_after: float) -> None:
        super().__init__(f"请求频率超限（{key}），{retry_after:.2f}s 后可重试")
        self.key = key
        self.retry_after = retry_after
