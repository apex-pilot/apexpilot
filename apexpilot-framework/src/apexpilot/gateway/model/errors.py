"""模型网关的失败语义。

分三类，因为调用方能采取的动作完全不同：

- **路由找不到**（``model_not_found``）：换个名字重试，或说明调用方拼错了；
- **没权限**（``forbidden``）：去要 scope，重试无用；
- **超配额**（``quota_exceeded``）：等额度释放或提额，带 ``retry_after``。

把这三类压成一句"模型调用失败"，调用方只能盲目重试——而重试对后两类都是白费。
"""

from __future__ import annotations

from typing import Any, Optional

__all__ = (
    "BreakerOpenError",
    "ModelGatewayError",
    "ModelRouteNotFoundError",
    "ModelScopeForbiddenError",
    "QuotaExceededError",
    "RetryExhaustedError",
    "StreamInterruptedError",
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


# ---------------------------------------------------------------- 韧性（Q-15）
class BreakerOpenError(ModelGatewayError):
    """目标路由熔断中，且没有可用的降级路由。

    错误码是 ``breaker_open`` 而不是 ``model_unavailable``：前者告诉调用方
    "等一会儿再来，别改请求"，后者会让人去怀疑参数——排查方向完全不同。
    """

    code = "breaker_open"

    def __init__(self, route: str, *, retry_after: Optional[float] = None) -> None:
        hint = f"，建议 {retry_after:.1f}s 后重试" if retry_after else ""
        super().__init__(f"路由 {route!r} 处于熔断状态，本次未发出真实调用{hint}")
        self.route = route
        self.retry_after = retry_after


class RetryExhaustedError(ModelGatewayError):
    """重试用尽且无降级路由可走。

    带 ``attempted``（真实调用次数）与 ``usage``：后者给结算用——重试中间态不记账，
    但最后一次真的花了 token。``last_error`` 保留原始异常，否则调用方拿到的报错
    里只剩"重试失败"，真正的原因（超时？5xx？）反而丢了。
    """

    code = "retry_exhausted"

    def __init__(
        self,
        route: str,
        *,
        attempted: int,
        last_error: Optional[BaseException] = None,
        usage: Any = None,
    ) -> None:
        reason = f"：{last_error}" if last_error is not None else ""
        super().__init__(f"路由 {route!r} 重试 {attempted} 次后仍失败{reason}")
        self.route = route
        self.attempted = attempted
        self.last_error = last_error
        self.usage = usage


class StreamInterruptedError(ModelGatewayError):
    """流式已产出 chunk 后中断。

    **不允许静默重试**：前端已经渲染了前几个 chunk，再重来一次会拼出两段不连续的
    文本，而用户看到的是一句"语法通顺但意思错"的话——比直接报错糟得多。

    ``resume_hint`` 给前端一个明确动作（重新发起整轮），不是让它自己猜。
    """

    code = "stream_interrupted"

    def __init__(self, route: str, *, chunks: int, kind: str = "unknown") -> None:
        super().__init__(
            f"路由 {route!r} 在已产出 {chunks} 个 chunk 后中断（{kind}）："
            "不重试以避免拼出两段不连续的文本；请重新发起"
        )
        self.route = route
        self.chunks = chunks
        self.kind = kind
        self.resume_hint = "restart"
