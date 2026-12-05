"""模型网关的失败语义。

分三类，因为调用方能采取的动作完全不同：

- **路由找不到**（``model_not_found``）：换个名字重试，或说明调用方拼错了；
- **没权限**（``forbidden``）：去要 scope，重试无用；
- **超配额**（``quota_exceeded``）：等额度释放或提额，带 ``retry_after``。

把这三类压成一句"模型调用失败"，调用方只能盲目重试——而重试对后两类都是白费。
"""

from __future__ import annotations

from typing import Optional

__all__ = (
    "ModelGatewayError",
    "ModelRouteNotFoundError",
    "ModelScopeForbiddenError",
    "QuotaExceededError",
)


class ModelGatewayError(Exception):
    """模型网关错误基类。``str(exc)`` 固定形如 ``code: 说明``。"""

    code = "model_gateway"

    def __init__(self, message: str) -> None:
        super().__init__(f"{self.code}: {message}")


class ModelRouteNotFoundError(ModelGatewayError):
    """路由表里没有这个名字。附带已知路由，便于调用方自助纠错。"""

    code = "model_not_found"

    def __init__(self, requested: str, available: tuple[str, ...] = ()) -> None:
        self.requested = requested
        self.available = available
        hint = f"；可用：{', '.join(available)}" if available else "；路由表为空"
        super().__init__(f"未知模型路由 {requested!r}{hint}")


class ModelScopeForbiddenError(ModelGatewayError):
    """缺少该路由要求的 scope。"""

    code = "forbidden"

    def __init__(self, required: str, subject: str) -> None:
        self.required = required
        self.subject = subject
        super().__init__(f"主体 {subject!r} 缺少所需 scope {required!r}")


class QuotaExceededError(ModelGatewayError):
    """超出配额。

    ``retry_after`` 是"至少要等多久才可能有额度释放"（秒）：

    - 窗口口径：保守取整个窗口长度——滑动窗口下最老的记录要过期才有空间，
      精确值需要账本反查最老记录，收益不抵复杂度；
    - 累计口径：``None``。额度永不恢复，等没有意义，调用方应当去提额。
    """

    code = "quota_exceeded"

    def __init__(
        self,
        message: str,
        *,
        limit_name: str = "",
        retry_after: Optional[float] = None,
        used: int = 0,
        limit_tokens: int = 0,
    ) -> None:
        super().__init__(message)
        self.limit_name = limit_name
        self.retry_after = retry_after
        self.used = used
        self.limit_tokens = limit_tokens
