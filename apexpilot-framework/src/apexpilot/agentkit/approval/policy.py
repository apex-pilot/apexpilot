"""聚合规则：把一组票算成一个结论。

写成纯函数而不是塞进服务方法，是因为「什么算通过」是最容易被悄悄改坏的业务规则，
必须能被单独测——二十行表驱动用例就能锁死，不必靠集成测试间接验证。
"""

from __future__ import annotations

from typing import Sequence

from .models import ApprovalDecision, ApprovalMode, ApprovalPolicy, Decision

__all__ = ("evaluate", "approved_approvers")


def approved_approvers(decisions: Sequence[ApprovalDecision]) -> frozenset[str]:
    """投了赞成票的人（按人去重：同一个人多张票只算一次）。"""
    return frozenset(d.approver for d in decisions if d.decision is Decision.APPROVE)


def evaluate(policy: ApprovalPolicy, decisions: Sequence[ApprovalDecision]) -> Decision | None:
    """返回终局决策；``None`` 表示还没到阈值。

    顺序有讲究：**先看否决**。哪怕已经湊够赞成票，只要有人反对就否决——
    多签的意义是「没有人强烈反对」，而不是「赞成票够了就无视反对」。
    """
    if any(d.decision is Decision.REJECT for d in decisions):
        return Decision.REJECT

    approved = approved_approvers(decisions)
    if not approved:
        return None

    if policy.mode is ApprovalMode.ANY:
        return Decision.APPROVE

    if policy.mode is ApprovalMode.ALL:
        # 已由 ApprovalPolicy 保证 assignees 非空
        return Decision.APPROVE if set(policy.assignees) <= approved else None

    # QUORUM：required 由 ApprovalPolicy 保证非 None 且 >= 1
    required = policy.required or 0
    return Decision.APPROVE if len(approved) >= required else None
