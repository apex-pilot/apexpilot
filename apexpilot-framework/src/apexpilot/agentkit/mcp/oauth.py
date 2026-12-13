"""MCP 的 OAuth 2.1 授权（授权码 + PKCE），零第三方依赖。

## 为什么必须有

MCP 规范里远程 server 普遍要求 OAuth 授权。SDK 能握手、能列工具、能调用，
但面对一个「先拿 token 再来」的 server 时，使用者只能自己实现整套授权码流程
——而这套流程的细节（PKCE、state、token 刷新、过期时钟偏差）最容易写错。

## 覆盖范围

- 授权码 + **PKCE(S256)**：本地应用没有 client_secret 也能安全授权；
- token 交换与**自动刷新**：``headers()`` 在过期前自动换新，调用方无感；
- 与 MCP 传输的接法：传给 ``StreamableHttpTransport`` 的 ``header_provider``，
  每次 POST 前取一次头（token 中途过期也能续上）。

**不覆盖**（有意为之，写在这里避免"以为做了"）：授权服务器元数据发现
（``/.well-known/oauth-authorization-server``）、动态客户端注册、设备码流程。
这三项需要与具体供应商对齐，硬做一个通用的反而更容易出错；需要时按
:class:`OAuthClient` 的形状再包一层即可。

## 拿 token 放哪

:class:`OAuthClient` 持有内存中的 token，**不负责持久化**。想落盘请用
``CredentialProvider``（档 3 协议）——凭证不该由 SDK 替宿主决定存在哪。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping, Sequence

__all__ = ("OAuthClient", "OAuthError", "OAuthToken", "new_pkce_pair")

logger = logging.getLogger(__name__)

#: 提前多少秒视为过期。时钟偏差 + 网络往返都要留余量，60 秒是保守值。
_DEFAULT_SKEW = 60.0


class OAuthError(Exception):
    """授权流程失败（配置错误、换 token 被拒、刷新失败）。"""

    def __init__(self, message: str, *, code: str = "") -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class OAuthToken:
    """一次授权拿到的凭证。

    ``expires_at`` 是 **epoch 秒**；``None`` 表示不过期（少数 server 这样返回）。
    """

    access_token: str
    token_type: str = "Bearer"
    expires_at: float | None = None
    refresh_token: str | None = None
    scope: str = ""

    def is_expired(self, skew: float = _DEFAULT_SKEW) -> bool:
        if self.expires_at is None:
            return False
        return time.time() >= (self.expires_at - skew)

    def with_expiry_from_now(self, expires_in: float | None) -> OAuthToken:
        if expires_in is None:
            return replace(self, expires_at=None)
        return replace(self, expires_at=time.time() + float(expires_in))

    def to_mapping(self) -> dict[str, Any]:
        """可序列化形式（供宿主落进 CredentialProvider）。"""
        return {
            "access_token": self.access_token,
            "token_type": self.token_type,
            "expires_at": self.expires_at,
            "refresh_token": self.refresh_token,
            "scope": self.scope,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> OAuthToken:
        access = data.get("access_token")
        if not isinstance(access, str) or not access:
            raise OAuthError("OAuthToken 缺少 access_token")
        raw_exp = data.get("expires_at")
        return cls(
            access_token=access,
            token_type=str(data.get("token_type") or "Bearer"),
            expires_at=float(raw_exp) if raw_exp is not None else None,
            refresh_token=data.get("refresh_token") or None,
            scope=str(data.get("scope") or ""),
        )


class OAuthClient:
    """MCP 的 OAuth 客户端。

    :param client_id: 客户端标识（授权服务器分配的）。
    :param token_endpoint: token 端点完整 URL。
    :param authorization_endpoint: 授权端点完整 URL。
    :param client_secret: 机密客户端才需要；公开客户端留空（走 PKCE）。
    :param redirect_uri: 授权回调地址。
    :param scopes: 申请的 scope 列表。
    :param transport: 可注入的发送函数，签名 ``(url, headers, body, timeout) -> dict``；
        默认用 urllib。测试与自建连接池从这里接。
    """

    __slots__ = (
        "_client_id",
        "_client_secret",
        "_token_endpoint",
        "_authorization_endpoint",
        "_redirect_uri",
        "_scopes",
        "_timeout",
        "_transport",
        "_token",
        "_pending_verifier",
    )

    def __init__(
        self,
        *,
        client_id: str,
        token_endpoint: str,
        authorization_endpoint: str,
        client_secret: str | None = None,
        redirect_uri: str | None = None,
        scopes: Sequence[str] = (),
        timeout: float = 30.0,
        transport: (
            Callable[[str, Mapping[str, str], bytes, float], Mapping[str, Any]] | None
        ) = None,
    ) -> None:
        for name, value in (
            ("client_id", client_id),
            ("token_endpoint", token_endpoint),
            ("authorization_endpoint", authorization_endpoint),
        ):
            if not value or not str(value).strip():
                raise OAuthError(f"OAuthClient 需要 {name}")
        if timeout <= 0:
            raise OAuthError(f"timeout 必须为正数，当前 {timeout!r}")

        self._client_id = client_id.strip()
        self._client_secret = (client_secret or "").strip() or None
        self._token_endpoint = token_endpoint.strip()
        self._authorization_endpoint = authorization_endpoint.strip()
        self._redirect_uri = (redirect_uri or "").strip() or None
        self._scopes = tuple(scopes)
        self._timeout = float(timeout)
        self._transport = transport or _urllib_transport
        self._token: OAuthToken | None = None
        #: 最近一次 authorization_url() 产生的 verifier，供 exchange() 缺省使用
        self._pending_verifier: str | None = None

    # ------------------------------------------------------------------ 状态
    @property
    def token(self) -> OAuthToken | None:
        return self._token

    def set_token(self, token: OAuthToken | Mapping[str, Any]) -> None:
        """直接注入凭证（例如从 ``CredentialProvider`` 读出来）。"""
        self._token = token if isinstance(token, OAuthToken) else OAuthToken.from_mapping(token)

    def clear_token(self) -> None:
        self._token = None

    # ------------------------------------------------------------------ 授权
    def authorization_url(self, *, state: str | None = None) -> tuple[str, str]:
        """生成授权 URL 与对应的 PKCE ``code_verifier``。

        返回 ``(url, code_verifier)``。用户把 url 交给浏览器，回调拿到 ``code`` 后
        调 :meth:`exchange`——``code_verifier`` 可以不传，本类会记住最近一次生成的。
        """
        verifier, challenge = new_pkce_pair()
        self._pending_verifier = verifier
        params = {
            "response_type": "code",
            "client_id": self._client_id,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state or _new_state(),
        }
        if self._redirect_uri:
            params["redirect_uri"] = self._redirect_uri
        if self._scopes:
            params["scope"] = " ".join(self._scopes)
        sep = "&" if "?" in self._authorization_endpoint else "?"
        return f"{self._authorization_endpoint}{sep}{urllib.parse.urlencode(params)}", verifier

    async def exchange(self, code: str, code_verifier: str | None = None) -> OAuthToken:
        """用授权码换 token。"""
        if not code or not code.strip():
            raise OAuthError("exchange 需要 code")
        verifier = code_verifier or self._pending_verifier
        if not verifier:
            raise OAuthError(
                "缺少 code_verifier：请先用 authorization_url() 生成，或显式传入"
            )
        form: dict[str, str] = {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "client_id": self._client_id,
        }
        if self._redirect_uri:
            form["redirect_uri"] = self._redirect_uri
        if self._client_secret:
            form["client_secret"] = self._client_secret

        token = await self._post_token(form)
        self._token = token
        self._pending_verifier = None
        return token

    async def refresh(self, token: OAuthToken | None = None) -> OAuthToken:
        """刷新 token。没有 refresh_token 就抛错（不要静默返回旧 token）。"""
        current = token or self._token
        if current is None:
            raise OAuthError("没有可刷新的 token")
        if not current.refresh_token:
            raise OAuthError("该 token 没有 refresh_token，无法自动刷新，需要重新授权")

        form: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": current.refresh_token,
            "client_id": self._client_id,
        }
        if self._client_secret:
            form["client_secret"] = self._client_secret

        fresh = await self._post_token(form)
        # 供应商不一定每次回新的 refresh_token，沿用旧的
        if not fresh.refresh_token:
            fresh = replace(fresh, refresh_token=current.refresh_token)
        self._token = fresh
        return fresh

    # ------------------------------------------------------------------ 取头
    def headers(self, *, skew: float = _DEFAULT_SKEW) -> Mapping[str, str]:
        """**同步**取鉴权头，需要时先刷新。

        同步是刻意的：它在 ``StreamableHttpTransport`` 的工作线程里被调用，
        那里不能 await。内部用 urllib 走同步请求。
        """
        token = self._token
        if token is None:
            raise OAuthError("尚未授权：先 exchange() 或 set_token()")
        if token.is_expired(skew):
            if not token.refresh_token:
                raise OAuthError("token 已过期且没有 refresh_token，需要重新授权")
            token = _run_sync(self.refresh(token))
        return {"Authorization": f"{token.token_type} {token.access_token}"}

    async def aheaders(self, *, skew: float = _DEFAULT_SKEW) -> Mapping[str, str]:
        """:meth:`headers` 的异步版本（事件循环内用这个，别阻塞）。"""
        token = self._token
        if token is None:
            raise OAuthError("尚未授权：先 exchange() 或 set_token()")
        if token.is_expired(skew):
            token = await self.refresh(token)
        return {"Authorization": f"{token.token_type} {token.access_token}"}

    # ------------------------------------------------------------------ 内部
    async def _post_token(self, form: Mapping[str, str]) -> OAuthToken:
        body = urllib.parse.urlencode(form).encode("utf-8")
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        payload = await _to_thread(
            self._transport, self._token_endpoint, headers, body, self._timeout
        )

        access = payload.get("access_token")
        if not isinstance(access, str) or not access:
            # 授权错误通常以 error/error_description 返回
            err = payload.get("error") or "access_token 缺失"
            desc = payload.get("error_description") or ""
            raise OAuthError(f"授权服务器拒绝：{err} {desc}".strip(), code=str(err))

        raw_expires = payload.get("expires_in")
        try:
            expires_in = float(raw_expires) if raw_expires is not None else None
        except (TypeError, ValueError):
            expires_in = None

        return OAuthToken(
            access_token=access,
            token_type=str(payload.get("token_type") or "Bearer"),
            refresh_token=payload.get("refresh_token") or None,
            scope=str(payload.get("scope") or ""),
        ).with_expiry_from_now(expires_in)

    def __repr__(self) -> str:
        return f"OAuthClient(client_id={self._client_id!r}, 已授权={self._token is not None})"


# --------------------------------------------------------------------- 工具


def new_pkce_pair() -> tuple[str, str]:
    """生成一对 PKCE 参数：``(code_verifier, code_challenge)``，方法固定 S256。

    单独公开出来，是因为**不是所有宿主都能用 :class:`OAuthClient`**：ApexPilot
    的 connector OAuth 要按自己的 state 存储、自己的 HTTP 客户端（json/form 两种
    请求体、飞书的业务错误码）走流程，但它仍然需要一对**正确**的 PKCE 参数。
    把这两行留在各宿主里重写，就等于把「S256 摘要是不是 base64url 无填充」这种
    细节复制 N 份——写错的时候表现为「授权服务器说 code_verifier 不匹配」，
    排查成本极高。

    返回的 verifier 是 43~128 字符的 URL 安全串（RFC 7636 §4.1）；challenge 是
    ``base64url(sha256(verifier))`` 去掉尾部 ``=``（§4.2）。
    """
    verifier = _new_verifier()
    return verifier, _challenge(verifier)


def _new_verifier() -> str:
    """PKCE verifier：43~128 字符的 URL 安全随机串。"""
    return base64.urlsafe_b64encode(secrets.token_bytes(48)).decode("ascii").rstrip("=")


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _new_state() -> str:
    return secrets.token_urlsafe(24)


async def _to_thread(fn: Callable[..., Any], *args: Any) -> Any:
    import asyncio

    return await asyncio.to_thread(fn, *args)


def _run_sync(coro: Any) -> Any:
    """在没有事件循环的线程里跑一个协程。

    工作线程（urllib 那条）里没有 running loop，``asyncio.run`` 是对的；
    若恰好在事件循环线程里被调用（误用），直接报错比死锁好。
    """
    import asyncio

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # 已经创建出来的协程必须显式关闭，否则会留下 "coroutine was never awaited"
    # 的告警（也意味着那次没跑完的刷新留下了未释放的资源）
    close = getattr(coro, "close", None)
    if close is not None:
        close()
    raise OAuthError(
        "headers() 不能在事件循环线程里调用（会阻塞）；请改用 await aheaders()"
    )


def _urllib_transport(
    url: str, headers: Mapping[str, str], body: bytes, timeout: float
) -> Mapping[str, Any]:
    request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        # OAuth 规范：错误也是 JSON 体，读出来再判断（400 不一定意味着失败得不明不白）
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001
            pass
        try:
            parsed = json.loads(detail)
        except (json.JSONDecodeError, TypeError):
            parsed = {}
        if isinstance(parsed, dict) and parsed.get("error"):
            return parsed
        raise OAuthError(f"token 端点返回 HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise OAuthError(f"token 端点不可达：{exc.reason}") from exc
    except TimeoutError as exc:
        raise OAuthError(f"token 端点超时（{timeout}s）") from exc

    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OAuthError(f"token 响应不是合法 JSON：{raw[:200]!r}") from exc
