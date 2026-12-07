"""租户失败语义。

四类分开的理由：调用方对它们的反应完全不同。

- ``tenant_required``：**没带租户**。客户端应补上租户上下文（或换成一个绑定了租户的凭证），
  重试同样的请求不会有任何变化；
- ``tenant_unknown``：**租户不存在**。多半是身份证书写错或租户已删；
- ``tenant_suspended``：**租户被停用**。这是运营动作，客户端应提示「联系管理员」，
  而不是重试——重试一千次也不会恢复；
- ``tenant_mismatch``：**凭证里的租户与请求头里的租户不一致**。这是**安全事件**，
  不是配置问题：合法客户端不会这么发，出现就说明有人在尝试跨租户。

全压成一句「租户错误」的话，上面四种情况在日志里长得一样，而它们的处置动作完全不同。
"""

from __future__ import annotations

from ...kernel.errors import ApexPilotError

__all__ = (
    "TenantError",
    "TenantMismatchError",
    "TenantRequiredError",
    "TenantSuspendedError",
    "TenantUnknownError",
)


class TenantError(ApexPilotError):
    """租户类错误基类。``str(exc)`` 固定形如 ``tenant_xxx: 说明``。"""

    code = "tenant"
    status = 403
    """HTTP 状态码。一律 403 而不是 404：404 会让攻击者能把「租户是否存在」试出来。"""

    def __init__(self, message: str) -> None:
        super().__init__(f"{self.code}: {message}")


class TenantRequiredError(TenantError):
    """请求没有租户上下文，而该接口要求必须有。"""

    code = "tenant_required"


class TenantUnknownError(TenantError):
    """租户不存在。"""

    code = "tenant_unknown"


class TenantSuspendedError(TenantError):
    """租户已停用/归档。带 ``status`` 让客户端能区分「欠费」还是「已注销」。"""

    code = "tenant_suspended"

    def __init__(self, tenant_id: str, status: str) -> None:
        super().__init__(f"租户 {tenant_id!r} 当前状态为 {status!r}，拒绝接入")
        self.tenant_id = tenant_id
        self.tenant_status = status


class TenantMismatchError(TenantError):
    """凭证声明的租户与请求头声明的不一致——按安全事件处理。"""

    code = "tenant_mismatch"

    def __init__(self, token_tenant: str, header_tenant: str) -> None:
        super().__init__(
            f"凭证属于租户 {token_tenant!r}，请求头声明 {header_tenant!r}；"
            "请求头不能覆盖凭证"
        )
        self.token_tenant = token_tenant
        self.header_tenant = header_tenant
