"""审批相关的错误。

分成两类：**调用方可以修正的**（授权、重复投票、缺策略）与**状态已变的**
（终态、已被别人先处理）。前者 `ApprovalError` 子类会带上足够定位的上下文，
后者直接复用 :mod:`apexpilot.agentkit.checkpoint` 的既有错误，避免两套语义。
"""

from __future__ import annotations

__all__ = (
    "ApprovalError",
    "UnauthorizedApproverError",
    "DuplicateDecisionError",
    "UnknownPolicyError",
)


class ApprovalError(Exception):
    """审批的基类错误。"""


class UnauthorizedApproverError(ApprovalError):
    """这个身份不在可审批人名单里。"""

    def __init__(self, approver: str, allowed: tuple[str, ...]) -> None:
        super().__init__(
            f"审批人 {approver!r} 不在可审批名单中（允许：{list(allowed)}）"
        )
        self.approver = approver
        self.allowed = allowed


class DuplicateDecisionError(ApprovalError):
    """同一个人对同一件事投了第二次票。

    不允许改主意是有意的：多签场景下「先批后撤」会让已聚合的结论失去依据，
    而且审计上无法确定以哪次为准。要改结论必须走一次新的审批流程。
    """

    def __init__(self, approval_id: str, approver: str) -> None:
        super().__init__(f"审批人 {approver!r} 已经对审批 {approval_id!r} 投过票")
        self.approval_id = approval_id
        self.approver = approver


class UnknownPolicyError(ApprovalError):
    """这个审批没有挂策略，无法判断谁有权批、要几票。"""

    def __init__(self, approval_id: str) -> None:
        super().__init__(
            f"审批 {approval_id!r} 没有挂策略——先调 open() 挂上 ApprovalPolicy，"
            "否则无法判断授权与票数阈值"
        )
        self.approval_id = approval_id
