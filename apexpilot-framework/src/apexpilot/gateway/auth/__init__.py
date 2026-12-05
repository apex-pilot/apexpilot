"""认证网关：凭证 → 身份。

双面结构（架构 §6.1）：

- **spi**：``TokenVerifier`` —— 校验能力由宿主机实现（HS256 是内置的一种）
- **impl**：``HmacTokenVerifier``、``RateLimiter``、六类失败语义
- **face**：``AuthGateway`` —— 唯一入口

为什么认证要排在所有网关最前：ADR-008 规定 Identity 必须在限流/租户/计量之前。
没有身份，限流键只能用凭证或 IP，两者都能被绕过。
"""

from __future__ import annotations

from .errors import (
    AuthError,
    ExpiredTokenError,
    InsufficientScopeError,
    InvalidTokenError,
    MissingCredentialError,
    RateLimitedError,
)
from .ratelimit import RateLimit, RateLimiter
from .service import AuthGateway
from .token import Claims, HmacTokenVerifier, TokenVerifier, sign_token

__all__ = (
    "AuthError",
    "AuthGateway",
    "Claims",
    "ExpiredTokenError",
    "HmacTokenVerifier",
    "InsufficientScopeError",
    "InvalidTokenError",
    "MissingCredentialError",
    "RateLimit",
    "RateLimitedError",
    "RateLimiter",
    "TokenVerifier",
    "sign_token",
)
