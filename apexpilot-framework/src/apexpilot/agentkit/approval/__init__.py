"""审批：谁批、几人批、超时怎么办、驳回后去哪。

分层原则——机制与业务语义分开：

- ``engine`` 的 ``interrupt`` 是**机制**：停在这里、落检查点、给一个 ``approval_id``
- ``checkpoint`` 是**状态机**：``pending → approved/rejected/expired/cancelled``
- 本包是**业务语义**：授权、多签聚合、超时结算、驳回去向

规格见 ``docs/实施/P2-T18-approval规格.md``。
"""

from ..checkpoint import InterruptStatus
from .async_service import AsyncApprovalService
from .async_stores import AsyncApprovalStore, AsyncMemoryApprovalStore, AsyncSqlApprovalStore
from .errors import (
    ApprovalError,
    DuplicateDecisionError,
    UnauthorizedApproverError,
    UnknownPolicyError,
)
from .models import (
    ApprovalDecision,
    ApprovalMode,
    ApprovalPolicy,
    ApprovalRequest,
    Decision,
    RejectAction,
    TimeoutAction,
    is_expired,
)
from .policy import approved_approvers, evaluate
from .service import SYSTEM_TIMEOUT, ApprovalService
from .stores import ApprovalStore, MemoryApprovalStore, SqlApprovalStore

__all__ = (
    # 服务
    "ApprovalService",
    "AsyncApprovalService",
    "SYSTEM_TIMEOUT",
    # 模型
    "ApprovalPolicy",
    "ApprovalRequest",
    "ApprovalDecision",
    "ApprovalMode",
    "TimeoutAction",
    "RejectAction",
    "Decision",
    "InterruptStatus",
    "is_expired",
    # 聚合
    "evaluate",
    "approved_approvers",
    # 存储
    "ApprovalStore",
    "MemoryApprovalStore",
    "SqlApprovalStore",
    "AsyncApprovalStore",
    "AsyncMemoryApprovalStore",
    "AsyncSqlApprovalStore",
    # 错误
    "ApprovalError",
    "UnauthorizedApproverError",
    "DuplicateDecisionError",
    "UnknownPolicyError",
)
