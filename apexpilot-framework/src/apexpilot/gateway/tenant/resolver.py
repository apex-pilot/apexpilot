"""租户解析：从「这一堆线索」里定出唯一租户。

优先级是**固定**的：凭证 claim > 请求头 > 域名 > 兜底默认值。

为什么凭证必须压过请求头：请求头是客户端随便写的。若允许请求头覆盖凭证，
任何人加一行 ``x-tenant-id`` 就能读别家数据——这不是「灵活的接入方式」，
是权限提升漏洞。反过来，凭证优先时，请求头只能在**没有租户信息的凭证**上起作用
（比如平台级服务账号代客操作），这是它唯一合理的位置。
"""

from __future__ import annotations

from collections.abc import Mapping

from ...kernel.policy import Principal
from .errors import TenantMismatchError
from .models import ResolvedTenant

__all__ = ("DEFAULT_HEADER", "TenantResolver")

#: 租户请求头。用 ``x-`` 前缀而不是自定义大驼峰：反代与网关默认会转发它。
DEFAULT_HEADER = "x-tenant-id"


class TenantResolver:
    """按固定优先级解析租户。

    :param header: 租户请求头名。
    :param allow_header: 是否允许请求头参与解析。多租户 SaaS 关掉它更安全：
        一律以凭证为准，少一条可被伪造的输入。
    :param trust_host: 是否从域名首段取租户（``acme.example.com`` → ``acme``）。
        默认关：域名由反代决定，宿主网络配置一旦改错就会把所有人解析到同一个租户。
    :param default_tenant: 兜底租户。只给单租户部署用；多租户场景**不要配**，
        它会把「忘了带租户」静默变成「落进默认租户」。
    """

    __slots__ = ("_allow_header", "_default", "_header", "_trust_host")

    def __init__(
        self,
        *,
        header: str = DEFAULT_HEADER,
        allow_header: bool = True,
        trust_host: bool = False,
        default_tenant: str | None = None,
    ) -> None:
        if not isinstance(header, str) or not header.strip():
            raise ValueError("header 必须是非空字符串")
        self._header = header.strip().lower()
        self._allow_header = bool(allow_header)
        self._trust_host = bool(trust_host)
        self._default = (default_tenant or "").strip() or None

    @property
    def header_name(self) -> str:
        """请求头名（小写）。中间件要用它去 scope 里取值。"""
        return self._header

    @property
    def default_tenant(self) -> str | None:
        return self._default

    def resolve(
        self,
        *,
        principal: Principal | None = None,
        headers: Mapping[str, str] | None = None,
        host: str = "",
    ) -> ResolvedTenant | None:
        """解析租户。解析不出来返回 ``None``——要不要报错由服务层按 ``required`` 决定。"""
        token_tenant = (principal.tenant_id if principal is not None else None) or ""
        token_tenant = token_tenant.strip()

        header_tenant = ""
        if self._allow_header and headers:
            header_tenant = str(headers.get(self._header, "") or "").strip()

        if token_tenant and header_tenant and token_tenant != header_tenant:
            # 冲突当场报，且**不**悄悄采信任何一方：采信凭证等于忽略一次越权尝试，
            # 采信请求头等于制造越权。
            raise TenantMismatchError(token_tenant, header_tenant)

        if token_tenant:
            return ResolvedTenant(tenant_id=token_tenant, source="token")
        if header_tenant:
            return ResolvedTenant(tenant_id=header_tenant, source="header")

        if self._trust_host:
            label = _first_label(host)
            if label:
                return ResolvedTenant(tenant_id=label, source="host")

        if self._default:
            return ResolvedTenant(tenant_id=self._default, source="default")
        return None


def _first_label(host: str) -> str:
    """取域名首段。端口与 IPv4 一律不认——它们不是租户标识，误认会把请求打错租户。"""
    if not host:
        return ""
    host = host.split(":", 1)[0].strip().lower()
    if not host or host.replace(".", "").isdigit():
        return ""
    parts = host.split(".")
    # 至少要 3 段：``acme.example.com`` 的首段是租户，``example.com`` 的首段只是域名主体。
    # 把裸域也认成租户，会让「上线时用 example.com 访问」直接落进一个叫 example 的租户。
    if len(parts) < 3:
        return ""
    label = parts[0]
    # www/api 这类是基础设施名，不是租户
    if label in {"www", "api", "app", "admin"}:
        return ""
    return label
