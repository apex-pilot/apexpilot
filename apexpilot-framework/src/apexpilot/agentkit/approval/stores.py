"""审批策略与投票的存储。

与 ``checkpoint`` 分开存是有意的：状态机（``PendingInterrupt``）回答「现在是什么状态」，
这里回答「谁投了什么、按什么规则算」。把两者混在一张表里，任何一次状态跃迁都要
连带改写业务配置，审计时也分不清「这条是策略要求的还是人手动改的」。

``record`` 必须原子——并发投票下「先查重再追加」两步分开做，同一个人就能投进两票。
"""

from __future__ import annotations

import threading
from typing import Protocol, Sequence, runtime_checkable

from .errors import DuplicateDecisionError
from .models import ApprovalDecision, ApprovalRequest

__all__ = ("ApprovalStore", "MemoryApprovalStore")


@runtime_checkable
class ApprovalStore(Protocol):
    """策略与投票的存储。"""

    def attach(self, request: ApprovalRequest) -> None:
        """挂上策略。同一个 ``approval_id`` 重复挂会覆盖——策略是配置，允许修正。"""
        ...

    def has_request(self, approval_id: str) -> bool:
        """是否已挂策略。"""
        ...

    def request_of(self, approval_id: str) -> ApprovalRequest:
        """取策略；没挂时抛 :class:`UnknownPolicyError`。"""
        ...

    def record(self, decision: ApprovalDecision) -> None:
        """**原子**追加一张票。同一 ``approver`` 重复投抛 :class:`DuplicateDecisionError`。"""
        ...

    def decisions_of(self, approval_id: str) -> Sequence[ApprovalDecision]:
        """按投票先后返回全部票。"""
        ...


class MemoryApprovalStore:
    """进程内实现。进程重启即丢——生产要换关系库实现同一个协议。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: dict[str, ApprovalRequest] = {}
        self._decisions: dict[str, list[ApprovalDecision]] = {}

    def attach(self, request: ApprovalRequest) -> None:
        with self._lock:
            self._requests[request.approval_id] = request

    def has_request(self, approval_id: str) -> bool:
        with self._lock:
            return approval_id in self._requests

    def request_of(self, approval_id: str) -> ApprovalRequest:
        # 延迟 import 避免与 errors 形成环（errors 不依赖 models，但 models 依赖 checkpoint）
        from .errors import UnknownPolicyError

        with self._lock:
            request = self._requests.get(approval_id)
        if request is None:
            raise UnknownPolicyError(approval_id)
        return request

    def record(self, decision: ApprovalDecision) -> None:
        with self._lock:
            bucket = self._decisions.setdefault(decision.approval_id, [])
            # 查重与追加在同一个临界区里：分成两步的话，两个人同时投同一身份能一起通过。
            if any(existing.approver == decision.approver for existing in bucket):
                raise DuplicateDecisionError(decision.approval_id, decision.approver)
            bucket.append(decision)

    def decisions_of(self, approval_id: str) -> Sequence[ApprovalDecision]:
        with self._lock:
            return tuple(self._decisions.get(approval_id, ()))

    # ---------------------------------------------------------------- 维护
    def clear(self) -> None:
        with self._lock:
            self._requests.clear()
            self._decisions.clear()
