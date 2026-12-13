"""插件运行时上下文 ``Ctx`` —— 插件拿到宿主能力的唯一入口

这个模块属于**框架侧**（随 SDK 分发），不属于任何宿主：容器、客户端本机、
宿主内嵌三种执行形态共享同一份实现，宿主只负责在调用时把身份与密钥注入进来。

三条约束：
- 身份不由插件自己决定：``user_id`` / ``plugin_id`` 由调用方注入；
- 不暴露文件系统、环境变量、数据库连接；
- 出网统一走 ``ctx.http``（宿主侧还有 egress 网关做拓扑级兜底）。

因此本模块只允许依赖标准库。``httpx`` 在 ``HttpClient.request`` 里延迟 import ——
不用网络的插件在没有 httpx 的环境里也能正常加载。
"""

from __future__ import annotations

import ipaddress
import logging
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlparse

DEFAULT_TIMEOUT = 20.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 单次响应上限 2MB，防内存打爆

# SSRF 第二道防线（第一道是容器网络的 egress 网关）
_PRIVATE_NETS = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),  # 云元数据
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
]

_BLOCKED_HOSTNAMES = {"localhost", "metadata", "instance-data"}


class PluginError(Exception):
    """插件执行期错误（会被 runner 序列化回调用方）。"""

    def __init__(self, message: str, *, code: str = "plugin_error") -> None:
        super().__init__(message)
        self.code = code


def _assert_url_allowed(url: str) -> None:
    """拒绝内网/元数据地址（即使容器网络被误配成 full 也兜一层）。"""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise PluginError(f"只允许 http/https，收到: {parsed.scheme}", code="bad_scheme")
    host = (parsed.hostname or "").lower()
    if not host:
        raise PluginError("URL 缺少 host", code="bad_url")
    if host in _BLOCKED_HOSTNAMES:
        raise PluginError(f"禁止访问内网主机: {host}", code="ssrf_blocked")

    # 字面量 IP 直接判；域名解析交给容器网络层（这里只做快速拦截，避免 DNS 开销）
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return
    for net in _PRIVATE_NETS:
        if ip in net:
            raise PluginError(f"禁止访问内网地址: {host}", code="ssrf_blocked")


def host_allowed(host: str, patterns: list[str] | None) -> bool:
    """域名白名单匹配（支持 ``*.example.com`` 通配）。

    ``None`` = 不做白名单限制（仅供宿主内部/测试使用）；
    ``[]`` = 一个都不允许 —— 这是插件未声明出网时的默认状态，最安全。

    公开不是因为插件应该自己调它，而是宿主生成器、容器配置、规则校验需要同一个
    匹配语义 —— 各写一份必然分歧（比如一个认 ``*.`` 也匹配裸域名、另一个不认）。
    """
    if patterns is None:
        return True
    target = (host or "").strip().lower().rstrip(".")
    if not target:
        return False
    for raw in patterns:
        pat = str(raw or "").strip().lower().rstrip(".")
        if not pat:
            continue
        if pat.startswith("*."):
            base = pat[2:]
            # *.example.com 同时匹配 example.com 本身（常见预期）
            if target == base or target.endswith(f".{base}"):
                return True
        elif target == pat:
            return True
    return False


class HttpResponse:
    """极简响应对象（只保留插件真正需要的字段，避免把 httpx 对象漏给插件）。"""

    __slots__ = ("status_code", "_body", "headers")

    def __init__(self, status_code: int, body: bytes, headers: dict[str, str]) -> None:
        self.status_code = status_code
        self._body = body
        self.headers = headers

    @property
    def text(self) -> str:
        return self._body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        import json

        return json.loads(self.text)

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<HttpResponse {self.status_code} {len(self._body)}B>"


class HttpClient:
    """受限 HTTP 客户端：超时、响应大小、内网拦截、域名白名单四件事强制生效。"""

    def __init__(
        self,
        timeout: float = DEFAULT_TIMEOUT,
        *,
        allow_private: bool = False,
        allowed_hosts: list[str] | None = None,
    ) -> None:
        self.timeout = timeout
        self.allow_private = allow_private
        # None = 不做域名限制（仅供宿主内部/测试）；[] = 一个都不允许
        self.allowed_hosts = allowed_hosts

    async def request(self, method: str, url: str, **kwargs: Any) -> HttpResponse:
        if not self.allow_private:
            _assert_url_allowed(url)

        # 域名白名单 —— 这一层才是真正的「出网管控」。
        # 容器网络切到 bridge 后 docker 无法做域名级限制，但插件的 AST 白名单
        # 已经禁掉了 socket/httpx/requests，出网只能走这里，所以在这里拦 = 全拦。
        if not host_allowed(urlparse(url).hostname or "", self.allowed_hosts):
            raise PluginError(
                f"域名 {urlparse(url).hostname} 不在白名单内（请在插件页配置出网域名）",
                code="host_not_allowed",
            )

        import httpx  # 容器镜像内预装；延迟 import 让无网络插件也能加载

        kwargs.setdefault("timeout", self.timeout)
        kwargs.setdefault("follow_redirects", False)  # 防跳转绕过 SSRF 检查

        async with httpx.AsyncClient() as client:
            async with client.stream(method.upper(), url, **kwargs) as resp:
                chunks: list[bytes] = []
                size = 0
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        raise PluginError(
                            f"响应超过 {MAX_RESPONSE_BYTES} 字节上限", code="response_too_large"
                        )
                    chunks.append(chunk)
                return HttpResponse(resp.status_code, b"".join(chunks), dict(resp.headers))

    async def get(self, url: str, **kwargs: Any) -> HttpResponse:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> HttpResponse:
        return await self.request("POST", url, **kwargs)

    async def put(self, url: str, **kwargs: Any) -> HttpResponse:
        return await self.request("PUT", url, **kwargs)

    async def delete(self, url: str, **kwargs: Any) -> HttpResponse:
        return await self.request("DELETE", url, **kwargs)


class Ctx:
    """插件上下文。**只能由调用方（宿主 / runner）构造**，插件不要自己 new。

    ``allowed_hosts``：省略表示「一个域名都不许」（默认最严）；显式传 ``None``
    才是「不限制」，只给宿主内部与测试用；插件出网的白名单由宿主从 manifest 解析后注入。
    """

    def __init__(
        self,
        *,
        user_id: str,
        plugin_id: str,
        call_id: str = "",
        http_timeout: float = DEFAULT_TIMEOUT,
        allow_private_network: bool = False,
        secrets: dict[str, str] | None = None,
        allowed_hosts: Sequence[str] | None = (),
    ) -> None:
        self.user_id = user_id
        self.plugin_id = plugin_id
        self.call_id = call_id
        self._secrets = dict(secrets or {})
        # 省略 = 全禁（最安全的默认）；显式传 ``None`` 才是「不限制域名」
        self.allowed_hosts: list[str] | None = (
            None if allowed_hosts is None else list(allowed_hosts)
        )
        self._http = HttpClient(
            http_timeout,
            allow_private=allow_private_network,
            allowed_hosts=self.allowed_hosts,
        )
        self._log = logging.getLogger(f"ext.{plugin_id}")

    def secret(self, name: str, default: str = "") -> str:
        """取用户为该插件配置的密钥。

        取不到时返回 ``default`` 而不是抛异常 —— 插件应该自己优雅降级（比如提示
        "请先在插件页配置 feishu_token"），而不是让整个工具崩掉。

        ⚠️ 不要把返回值写进日志、返回体或异常信息；它只该进 HTTP 请求头。
        """
        return self._secrets.get(str(name), default)

    def has_secret(self, name: str) -> bool:
        """是否已经配置了某个密钥（用于给出友好的提示）。"""
        return str(name) in self._secrets

    @property
    def http(self) -> HttpClient:
        return self._http

    @property
    def log(self) -> logging.Logger:
        return self._log

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Ctx plugin={self.plugin_id} user={self.user_id}>"


__all__ = [
    "Ctx",
    "HttpClient",
    "HttpResponse",
    "PluginError",
    "DEFAULT_TIMEOUT",
    "MAX_RESPONSE_BYTES",
    "host_allowed",
]
