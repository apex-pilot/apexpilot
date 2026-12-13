"""短期签名 URL：给「浏览器标签发不出 Authorization 头」的那类请求发限时凭证。

## 为什么必须有

``<img>`` / ``<video>`` / ``<a download>`` / ``window.open`` 都不带请求头。历史上
的偷懒做法是把完整 JWT 塞进 ``?token=``——于是令牌进了浏览器历史、Referer 和
访问日志，一个 7 天有效的凭证就这么泄漏了。

正确做法是另发一张**限时、限定路径、限定主体**的签名：泄漏了也只到
``expires`` 为止，而且换个路径或换个用户就失效。

## 与对象存储 ``presign`` 的关系（别混）

:meth:`LocalFileStore.presign` 明确拒绝本地文件「预签名」——本地没有临时授权
这回事，伪造一个 ``file://`` URL 只会让人误以为拿到了限时凭证。

本模块解决的是**另一侧**：宿主自己的下载路由（``/api/media-assets/{id}/file``）
需要一个「服务端自签、服务端自验」的短凭证。两条路都通向「后端代理下载」，
只是凭证由谁签发不同：对象存储自己签，本地文件由宿主用本模块签。

## 密钥从哪来

**不要**直接拿会话密钥/JWT 密钥当 HMAC key。用 :meth:`UrlSigner.from_secret`
做一次 KDF 派生（PBKDF2 或 HKDF 都行），把「签名用途」和「登录用途」隔开：
一处泄漏不会横向打通。派生参数（salt / 迭代次数）由宿主定，SDK 只要求
「同一份输入永远得到同一把 key」。
"""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Callable, Optional
from urllib.parse import urlencode

__all__ = ("SignedUrlPolicy", "UrlSigner")

#: 签名覆盖的字段分隔符。**改它会作废所有在途 URL**，所以是常量而不是参数。
_FIELD_SEP = "|"


class SignedUrlPolicy:
    """签名参数的形状与有效期口径（宿主可整体替换）。"""

    __slots__ = (
        "default_ttl",
        "max_ttl",
        "min_ttl",
        "subject_param",
        "expires_param",
        "signature_param",
    )

    def __init__(
        self,
        *,
        default_ttl: int = 300,
        max_ttl: int = 3600,
        min_ttl: int = 60,
        subject_param: str = "user_id",
        expires_param: str = "expires",
        signature_param: str = "sig",
    ) -> None:
        if min_ttl < 1 or max_ttl < min_ttl:
            raise ValueError("有效期上下限不合法：要求 1 <= min_ttl <= max_ttl")
        if not 0 < default_ttl <= max_ttl:
            raise ValueError("default_ttl 必须在 (0, max_ttl] 内")
        for name in (subject_param, expires_param, signature_param):
            if not name or not str(name).strip():
                raise ValueError("参数名不能为空")
        self.default_ttl = int(default_ttl)
        self.max_ttl = int(max_ttl)
        self.min_ttl = int(min_ttl)
        self.subject_param = subject_param
        self.expires_param = expires_param
        self.signature_param = signature_param


class UrlSigner:
    """签发与校验短期签名 URL。

    :param key: 派生后的签名密钥（**不是**原始 secret，见 :meth:`from_secret`）。
    :param policy: 参数名与有效期口径。
    :param clock: 取当前时间的函数，测试注入用；默认 ``time.time``。
    """

    __slots__ = ("_key", "_policy", "_clock")

    def __init__(
        self,
        key: bytes,
        *,
        policy: Optional[SignedUrlPolicy] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        if not key:
            raise ValueError("UrlSigner 需要非空密钥；空密钥等于谁都能伪造")
        self._key = bytes(key)
        self._policy = policy or SignedUrlPolicy()
        self._clock = clock or time.time

    # ── 构造 ──

    @classmethod
    def from_secret(
        cls,
        secret: str | bytes,
        *,
        salt: bytes,
        iterations: int = 100_000,
        policy: Optional[SignedUrlPolicy] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> "UrlSigner":
        """用 PBKDF2-HMAC-SHA256 派生签名密钥。

        ``salt`` 承担「用途隔离」：同一个 secret 配不同 salt 得到互不相干的 key，
        所以签名泄漏不影响登录令牌，反之亦然。``salt`` 与 ``iterations`` 必须由宿主
        固定下来——换了等于作废所有在途 URL。
        """
        if not secret:
            raise ValueError("from_secret 需要非空 secret")
        if not salt:
            raise ValueError("from_secret 需要 salt（用途隔离靠它）")
        if iterations < 1:
            raise ValueError("iterations 必须为正数")
        raw = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
        key = hashlib.pbkdf2_hmac("sha256", raw, bytes(salt), int(iterations), dklen=32)
        return cls(key, policy=policy, clock=clock)

    @property
    def policy(self) -> SignedUrlPolicy:
        return self._policy

    # ── 签发 ──

    def sign(self, path: str, subject: str, *, ttl: Optional[int] = None) -> str:
        """返回带签名参数的完整路径（``path`` 里原有的 query 会保留）。"""
        if not path or not isinstance(path, str):
            raise ValueError("sign 需要路径")
        query = self.sign_query(path, subject, ttl=ttl)
        separator = "&" if "?" in path else "?"
        return f"{path}{separator}{query}"

    def sign_query(self, scope: str, subject: str, *, ttl: Optional[int] = None) -> str:
        """只返回签名 query（不含前导 ``?``）。

        ``scope`` 是被签名的范围：通常是一个路径，也可以是子域/项目 id——只要
        「签发」和「校验」两边传同一个值就行。给子域名代理拼 query 的场景用这个。
        """
        if not scope or not isinstance(scope, str):
            raise ValueError("sign_query 需要被签范围")
        subject_text = str(subject or "")
        if not subject_text:
            raise ValueError("sign_query 需要主体标识（空主体等于给所有人签）")
        policy = self._policy
        ttl_value = policy.default_ttl if ttl is None else int(ttl)
        ttl_value = max(policy.min_ttl, min(ttl_value, policy.max_ttl))
        expires = int(self._clock()) + ttl_value
        signature = self._digest(scope, subject_text, expires)
        return urlencode(
            {
                policy.subject_param: subject_text,
                policy.expires_param: expires,
                policy.signature_param: signature,
            }
        )

    # ── 校验 ──

    def verify(self, path: str, subject: str, expires: object, signature: object) -> bool:
        """校验四项：路径、主体、过期时间、签名。

        任一项不符都返回 ``False``（不抛异常）：这是**对外**入口，调用方只需要
        一个布尔值决定 403 还是放行；把「哪一项不对」回给客户端等于告诉攻击者
        怎么调参。
        """
        try:
            expires_at = int(expires)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return False
        if self._clock() > expires_at:
            return False
        if not isinstance(signature, str) or not signature:
            return False
        expected = self._digest(path, str(subject or ""), expires_at)
        # 长度不等时 compare_digest 会直接返回 False，但先挡掉明显不合法的输入
        if len(signature) != len(expected):
            return False
        return hmac.compare_digest(expected, signature)

    # ── 内部 ──

    def _digest(self, path: str, subject: str, expires: int) -> str:
        message = _FIELD_SEP.join((path, subject, str(expires))).encode("utf-8")
        return hmac.new(self._key, message, hashlib.sha256).hexdigest()

    def __repr__(self) -> str:
        return f"UrlSigner(policy={self._policy.default_ttl}s/{self._policy.max_ttl}s)"
