"""统一执行结果与标准错误（内核级，零第三方依赖）。

统一结果：``{success, data, error, artifacts, usage, duration_ms}``
统一错误：``{code, message, retryable, request_id, trace_id, category,
cause, provider_code, retry_after, user_safe_message}``

为什么放内核：这套模型是「一次执行的结果」的最小公共语义，不绑定任何宿主
（API / Trace / 前端都按同一份 JSON 消费）。宿主若要在上面加字段（执行 id、
计划上下文等），用组合或字段扩展，不要另起一套错误分类 —— 分类一旦分叉，
「这个错误能不能重试」就会在不同链路给出不同答案。

- ``ErrorInfo`` 可直接序列化为 JSON；
- 可重试性判断依据 ``ErrorInfo.category``（默认策略见 ``default_retryable``）；
- 本模块只定义类型与纯函数，无模块级状态、无 IO。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Optional

__all__ = (
    "ErrorCategory",
    "ErrorInfo",
    "ExecutionResult",
    "ok",
    "fail",
    "now_ms",
)


class ErrorCategory(str, Enum):
    """统一错误分类（可重试性判断依据）。"""

    VALIDATION = "VALIDATION"                  # 输入校验失败（不可重试）
    PERMISSION = "PERMISSION"                  # 权限不足（不可重试）
    NOT_FOUND = "NOT_FOUND"                    # 资源不存在（不可重试）
    USER_REJECTED = "USER_REJECTED"            # 用户拒绝（不可重试）
    RATE_LIMIT = "RATE_LIMIT"                  # 限流 429（可重试）
    TIMEOUT = "TIMEOUT"                        # 超时（可重试）
    NETWORK = "NETWORK"                        # 网络错误（可重试）
    PROVIDER = "PROVIDER"                      # Provider 5xx/不可用（可重试）
    RESOURCE_EXHAUSTED = "RESOURCE_EXHAUSTED"  # 资源耗尽/预算超限（可重试或终止）
    INTERNAL = "INTERNAL"                      # 内部错误（不可重试）
    UNKNOWN = "UNKNOWN"                        # 未知错误

    @property
    def default_retryable(self) -> bool:
        """分类默认是否可重试。"""
        return self in {
            ErrorCategory.RATE_LIMIT,
            ErrorCategory.TIMEOUT,
            ErrorCategory.NETWORK,
            ErrorCategory.PROVIDER,
        }


@dataclass
class ErrorInfo:
    """统一标准错误对象。"""

    code: str = "INTERNAL_ERROR"
    message: str = ""
    retryable: bool = False
    category: ErrorCategory = ErrorCategory.INTERNAL
    request_id: str = ""
    trace_id: str = ""
    cause: str = ""
    provider_code: str = ""
    retry_after: Optional[float] = None
    user_safe_message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        """序列化为统一 JSON 结构。"""
        return {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "category": self.category.value,
            "request_id": self.request_id,
            "trace_id": self.trace_id,
            "cause": self.cause,
            "provider_code": self.provider_code,
            "retry_after": self.retry_after,
            "user_safe_message": self.user_safe_message or self.message,
        }

    @classmethod
    def from_exception(
        cls,
        exc: BaseException,
        *,
        category: Optional[ErrorCategory] = None,
        code: str = "INTERNAL_ERROR",
        trace_id: str = "",
        request_id: str = "",
    ) -> "ErrorInfo":
        """从异常构造标准错误（分类默认推断）。"""
        cat = category or cls._infer_category(exc)
        return cls(
            code=code,
            message=str(exc) or exc.__class__.__name__,
            retryable=cat.default_retryable,
            category=cat,
            trace_id=trace_id,
            request_id=request_id,
            cause=f"{exc.__class__.__module__}.{exc.__class__.__name__}",
        )

    @staticmethod
    def _infer_category(exc: BaseException) -> ErrorCategory:
        """根据异常类型推断错误分类（启发式）。"""
        name = exc.__class__.__name__.lower()
        mod = exc.__class__.__module__.lower()
        if "timeout" in name or "deadline" in name:
            return ErrorCategory.TIMEOUT
        if "ratelimit" in name or "rate_limit" in name or "429" in str(exc):
            return ErrorCategory.RATE_LIMIT
        if any(k in name for k in ("permission", "forbidden", "unauthorized", "denied")):
            return ErrorCategory.PERMISSION
        if "notfound" in name or "missing" in name:
            return ErrorCategory.NOT_FOUND
        if any(k in name for k in ("connection", "network", "socket", "dns")) or "network" in mod:
            return ErrorCategory.NETWORK
        if any(k in name for k in ("validation", "valueerror", "typeerror", "param")):
            return ErrorCategory.VALIDATION
        if any(k in name for k in ("provider", "api", "http", "remote")):
            return ErrorCategory.PROVIDER
        return ErrorCategory.INTERNAL


@dataclass
class ExecutionResult:
    """统一执行结果。

    Attributes:
        success: 是否成功
        data: 结构化输出数据
        error: 失败时的标准错误
        artifacts: 产物引用列表（resource/asset id）
        usage: 用量统计（token/cost/duration）
        duration_ms: 耗时（毫秒）
    """

    success: bool = True
    data: Any = None
    error: Optional[ErrorInfo] = None
    artifacts: list = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    duration_ms: float = 0.0

    @property
    def error_dict(self) -> Optional[Dict[str, Any]]:
        return self.error.to_dict() if self.error else None

    def to_dict(self) -> Dict[str, Any]:
        """序列化为统一 JSON 结构。"""
        return {
            "success": self.success,
            "data": self.data,
            "error": self.error_dict,
            "artifacts": self.artifacts,
            "usage": self.usage,
            "duration_ms": round(self.duration_ms, 3),
        }


def ok(
    data: Any = None,
    artifacts: Optional[list] = None,
    usage: Optional[dict] = None,
) -> ExecutionResult:
    """快速构造成功结果。"""
    return ExecutionResult(success=True, data=data, artifacts=artifacts or [], usage=usage or {})


def fail(
    message: str,
    *,
    code: str = "INTERNAL_ERROR",
    category: ErrorCategory = ErrorCategory.INTERNAL,
    retryable: Optional[bool] = None,
    trace_id: str = "",
    request_id: str = "",
    cause: str = "",
    retry_after: Optional[float] = None,
) -> ExecutionResult:
    """快速构造失败结果。"""
    cat = category if isinstance(category, ErrorCategory) else ErrorCategory(category)
    retryable = cat.default_retryable if retryable is None else retryable
    return ExecutionResult(
        success=False,
        error=ErrorInfo(
            code=code,
            message=message,
            retryable=retryable,
            category=cat,
            trace_id=trace_id,
            request_id=request_id,
            cause=cause,
            retry_after=retry_after,
        ),
    )


def now_ms() -> float:
    """单调时钟（毫秒），用于耗时统计。"""
    return time.monotonic() * 1000.0
