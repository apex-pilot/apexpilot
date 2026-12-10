"""令牌校验：协议 + HS256 实现。

只内置 HS256：它用标准库 ``hmac`` 就够，零依赖。RS256/OIDC 需要 RSA 与
JWKS 拉取，属宿主环境的事——通过 ``TokenVerifier`` 协议注入，内核不引入依赖。

三个必须做对的点（架构 §6.3 点名的历史缺陷都属这一类）：

1. **拒绝 ``alg: none``**。不校验算法等于任何人都能伪造令牌——这是 JWT 最常见的坑。
2. **密钥为空直接拒绝构造**。空密钥参与派生等于密钥公开。
3. **用 ``hmac.compare_digest`` 比签名**。普通 ``==`` 会因提前返回泄露签名前缀。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from .errors import ExpiredTokenError, InvalidTokenError

__all__ = (
    "AsyncTokenVerifier",
    "Claims",
    "HmacTokenVerifier",
    "TokenVerifier",
    "sign_token",
)


@dataclass(frozen=True)
class Claims:
    """验签通过后的声明。

    字段名用 ``*_id`` 后缀，与下游的 ``kernel.policy.Principal`` 完全一致：
    这两个类型讲的是同一个概念（谁、哪个租户），两个名字只会让集成方在
    ``claims.subject`` 与 ``principal.subject_id`` 之间反复确认。

    ``sign_token(subject=...)`` 的参数名保留 ``subject``：那是**对外协议**的
    叫法（JWT 的 ``sub`` claim），不是 SDK 内部类型。
    """

    subject_id: str
    tenant_id: str | None = None
    scopes: frozenset[str] = frozenset()
    expires_at: float | None = None
    issued_at: float | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class TokenVerifier(Protocol):
    """令牌校验器。实现在宿主机（含 JWKS 拉取、公钥轮换等）。"""

    def verify(self, token: str) -> Claims: ...


@runtime_checkable
class AsyncTokenVerifier(Protocol):
    """令牌校验器（异步）。

    宿主的校验往往不止验签：还要查会话是否被撤销、用户是否已禁用、角色是否变更——
    这些都是数据库往返。同步接口在异步框架里只能靠「在线程池里跑」或「在事件循环里
    发同步请求」绕，前者要自己管执行器、后者会堵住整个循环，而校验发生在每个请求的
    入口，堵在这里等于全站排队。
    """

    async def verify(self, token: str) -> Claims: ...


class HmacTokenVerifier:
    """HS256 JWT 校验。"""

    __slots__ = ("_clock", "_leeway", "_secret")

    def __init__(
        self,
        secret: str | bytes,
        *,
        leeway: float = 0.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """
        :param leeway: 允许的时钟偏移（秒）。分布式部署下两边时钟不会完全一致，
            完全不宽限会让边缘令牌被误判为过期。
        """
        if isinstance(secret, str):
            secret = secret.encode("utf-8")
        if not isinstance(secret, bytes) or not secret:
            raise ValueError(
                "secret 必须是非空字符串或字节串——空密钥等于公开密钥，拒绝启动"
            )
        if len(secret) < 16:
            raise ValueError(
                f"secret 长度只有 {len(secret)} 字节，HS256 至少建议 16 字节；"
                "短密钥可被离线爆破"
            )
        if leeway < 0:
            raise ValueError(f"leeway 不能为负，当前为 {leeway!r}")
        self._secret = secret
        self._leeway = leeway
        self._clock: Callable[[], float] = clock if clock is not None else time.time

    def verify(self, token: str) -> Claims:
        if not isinstance(token, str) or not token.strip():
            raise InvalidTokenError("令牌为空")

        parts = token.strip().split(".")
        if len(parts) != 3:
            raise InvalidTokenError(
                f"JWT 应为三段（header.payload.signature），实际 {len(parts)} 段"
            )
        header_b64, payload_b64, signature_b64 = parts

        header = _load_json(_b64decode(header_b64), "header")
        algorithm = str(header.get("alg", ""))
        if algorithm != "HS256":
            raise InvalidTokenError(
                f"只接受 HS256，当前 alg={algorithm!r}"
                "（alg=none 的令牌一律拒绝——不校验算法等于允许任何人伪造）"
            )

        expected = hmac.new(
            self._secret, f"{header_b64}.{payload_b64}".encode("ascii"), hashlib.sha256
        ).digest()
        actual = _b64decode(signature_b64)
        if not hmac.compare_digest(expected, actual):
            raise InvalidTokenError("签名不匹配")

        payload = _load_json(_b64decode(payload_b64), "payload")
        self._check_time(payload)

        subject = _pick_subject(payload)
        return Claims(
            subject_id=subject,
            tenant_id=_pick_tenant(payload),
            scopes=_pick_scopes(payload),
            expires_at=_as_float(payload.get("exp")),
            issued_at=_as_float(payload.get("iat")),
            raw=payload,
        )

    def _check_time(self, payload: Mapping[str, Any]) -> None:
        now = self._clock()
        expires_at = _as_float(payload.get("exp"))
        if expires_at is not None and now > expires_at + self._leeway:
            raise ExpiredTokenError(f"令牌已于 {_ago(now - expires_at)}前过期")
        not_before = _as_float(payload.get("nbf"))
        if not_before is not None and now < not_before - self._leeway:
            raise InvalidTokenError(f"令牌尚未生效（nbf={not_before}）")


# ------------------------------------------------------------------ 工具
def _b64decode(segment: str) -> bytes:
    """base64url 解码。JWT 会去掉 ``=`` 填充，直接解会报错。"""
    padding = "=" * (-len(segment) % 4)
    try:
        return base64.urlsafe_b64decode(segment + padding)
    except (ValueError, TypeError) as exc:
        raise InvalidTokenError(f"base64url 解码失败：{exc}") from exc


def _load_json(raw: bytes, what: str) -> Mapping[str, Any]:
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise InvalidTokenError(f"JWT {what} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise InvalidTokenError(f"JWT {what} 应为 JSON 对象，实际是 {type(data).__name__}")
    return data


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidTokenError(f"时间声明必须是数字，当前为 {value!r}")
    return float(value)


def _pick_subject(payload: Mapping[str, Any]) -> str:
    for key in ("sub", "user_id", "uid"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    raise InvalidTokenError("令牌里没有 sub——无法确定主体身份")


def _pick_tenant(payload: Mapping[str, Any]) -> str | None:
    for key in ("tenant", "tid", "org"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _pick_scopes(payload: Mapping[str, Any]) -> frozenset[str]:
    """兼容两种写法：``scope`` 用空格分隔（OAuth 惯例），``scopes`` 用数组。"""
    raw = payload.get("scope")
    if isinstance(raw, str) and raw.strip():
        return frozenset(item for item in raw.split() if item)
    raw = payload.get("scopes")
    if isinstance(raw, (list, tuple)):
        return frozenset(str(item) for item in raw if str(item).strip())
    return frozenset()


def _ago(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f} 秒"
    if seconds < 3600:
        return f"{seconds / 60:.0f} 分钟"
    return f"{seconds / 3600:.1f} 小时"


def sign_token(
    secret: str | bytes,
    *,
    subject: str,
    tenant: str | None = None,
    scopes: frozenset[str] | tuple[str, ...] | list[str] = (),
    expires_in: float | None = 3600.0,
    issued_at: float | None = None,
    extra: Mapping[str, Any] | None = None,
    clock: Callable[[], float] | None = None,
) -> str:
    """签发一个 HS256 令牌。

    **生产环境不该用这个**：真实系统的令牌由 IDP 签发，SDK 只负责验。
    它存在的理由是让演示与本地联调不必自己写一遍 JWT 编码——那类手写实现
    十有八九会漏掉 ``alg`` 或时间字段。

    :param expires_in: 有效期（秒）。``None`` 表示不带 ``exp``（永不自动过期）——
        只在测试里用得到，生产必须设。
    """
    if isinstance(secret, str):
        secret = secret.encode("utf-8")
    if not secret:
        raise ValueError("secret 不能为空")

    now = (clock if clock is not None else time.time)()
    header = {"alg": "HS256", "typ": "JWT"}
    payload: dict[str, Any] = {"sub": subject, "iat": int(now)}
    if tenant:
        payload["tenant"] = tenant
    scope_list = [str(item) for item in scopes if str(item).strip()]
    if scope_list:
        payload["scope"] = " ".join(scope_list)
    if expires_in is not None:
        payload["exp"] = int(now + float(expires_in))
    if issued_at is not None:
        payload["iat"] = int(issued_at)
    if extra:
        payload.update(extra)

    head = _b64encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    body = _b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signature = hmac.new(secret, f"{head}.{body}".encode("ascii"), hashlib.sha256).digest()
    return f"{head}.{body}.{_b64encode(signature)}"


def _b64encode(raw: bytes) -> str:
    """base64url 无填充编码。JWT 规范要求去掉 ``=``。"""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
