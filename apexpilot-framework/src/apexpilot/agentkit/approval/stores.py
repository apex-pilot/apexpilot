"""审批策略与投票的存储。

与 ``checkpoint`` 分开存是有意的：状态机（``PendingInterrupt``）回答「现在是什么状态」，
这里回答「谁投了什么、按什么规则算」。把两者混在一张表里，任何一次状态跃迁都要
连带改写业务配置，审计时也分不清「这条是策略要求的还是人手动改的」。

``record`` 必须原子——并发投票下「先查重再追加」两步分开做，同一个人就能投进两票。
"""

from __future__ import annotations

import json
import threading
from typing import Protocol, Sequence, runtime_checkable

from ...kernel import RelationalStore
from .errors import ApprovalError, DuplicateDecisionError, UnknownPolicyError
from .models import (
    ApprovalDecision,
    ApprovalMode,
    ApprovalPolicy,
    ApprovalRequest,
    Decision,
    RejectAction,
    TimeoutAction,
)

__all__ = ("ApprovalStore", "MemoryApprovalStore", "SqlApprovalStore")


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


# ---------------------------------------------------------------- 关系库实现
def _dump_policy(policy: ApprovalPolicy) -> str:
    """策略存成 JSON。枚举存 ``.value``，不存 ``str(enum)``——
    后者在部分 Python 版本上是 ``ApprovalMode.ANY`` 这种不可还原的形式。"""
    return json.dumps(
        {
            "assignees": list(policy.assignees),
            "mode": policy.mode.value,
            "required": policy.required,
            "timeout_seconds": policy.timeout_seconds,
            "on_timeout": policy.on_timeout.value,
            "on_reject": policy.on_reject.value,
        },
        ensure_ascii=False,
        sort_keys=True,
    )


def _load_policy(text: str) -> ApprovalPolicy:
    """还原策略。**用构造器重建而不是绕过校验**：库里若存了 ALT 模式配空
    assignees 这种非法组合，这里会当场抛 ValueError，而不是带着它继续跑。"""
    try:
        raw = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise ApprovalError(f"策略的存储内容不是合法 JSON：{exc}") from exc
    if not isinstance(raw, dict):
        raise ApprovalError(f"策略的存储内容应为 JSON 对象，实际是 {type(raw).__name__}")
    try:
        required = raw.get("required")
        timeout_seconds = raw.get("timeout_seconds")
        return ApprovalPolicy(
            assignees=tuple(str(item) for item in raw.get("assignees") or ()),
            mode=ApprovalMode(str(raw["mode"])),
            required=None if required is None else int(required),
            timeout_seconds=None if timeout_seconds is None else float(timeout_seconds),
            on_timeout=TimeoutAction(str(raw["on_timeout"])),
            on_reject=RejectAction(str(raw["on_reject"])),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ApprovalError(f"策略的存储内容无法还原为 ApprovalPolicy：{exc}") from exc


class SqlApprovalStore:
    """关系库实现。

    两张表：``*_approval_requests`` 存策略，``*_approval_decisions`` 存票。
    分开的理由与内存版一致——状态跃迁与业务配置混一张表，审计时就分不清
    「这条是策略要求的还是人手动改的」。

    ``record`` 的原子性靠 ``INSERT ... WHERE NOT EXISTS``：查重和插入在同一条
    语句里由数据库完成。先 ``SELECT`` 再 ``INSERT`` 在默认隔离级别下两个并发
    请求能同时看到「没人投过」。
    """

    def __init__(self, store: RelationalStore, *, table_prefix: str = "agentkit") -> None:
        if not isinstance(table_prefix, str) or not table_prefix.strip():
            raise ValueError(f"table_prefix 必须是非空字符串，当前为 {table_prefix!r}")
        self._store = store
        prefix = table_prefix.strip()
        self._requests = f"{prefix}_approval_requests"
        self._decisions = f"{prefix}_approval_decisions"
        self._ensure_schema()

    @property
    def requests_table(self) -> str:
        return self._requests

    @property
    def decisions_table(self) -> str:
        return self._decisions

    def _ensure_schema(self) -> None:
        self._store.execute(
            f"CREATE TABLE IF NOT EXISTS {self._requests} ("
            " approval_id TEXT PRIMARY KEY,"
            " policy TEXT NOT NULL,"
            " deadline TEXT"
            ")"
        )
        self._store.execute(
            f"CREATE TABLE IF NOT EXISTS {self._decisions} ("
            " seq INTEGER PRIMARY KEY AUTOINCREMENT,"
            " approval_id TEXT NOT NULL,"
            " approver TEXT NOT NULL,"
            " decision TEXT NOT NULL,"
            " reason TEXT NOT NULL DEFAULT '',"
            " at TEXT NOT NULL,"
            " UNIQUE (approval_id, approver)"
            ")"
        )

    def attach(self, request: ApprovalRequest) -> None:
        """覆盖式挂载：策略是配置，允许修正。删与插在同一事务里，
        避免「删掉了但没插上」让审批变成没有策略的裸奔状态。"""
        with self._store.transaction():
            self._store.execute(
                f"DELETE FROM {self._requests} WHERE approval_id = ?", (request.approval_id,)
            )
            self._store.execute(
                f"INSERT INTO {self._requests} (approval_id, policy, deadline) VALUES (?, ?, ?)",
                (request.approval_id, _dump_policy(request.policy), request.deadline),
            )

    def has_request(self, approval_id: str) -> bool:
        rows = self._store.query(
            f"SELECT 1 AS hit FROM {self._requests} WHERE approval_id = ?", (approval_id,)
        )
        return bool(rows)

    def request_of(self, approval_id: str) -> ApprovalRequest:
        rows = self._store.query(
            f"SELECT approval_id, policy, deadline FROM {self._requests} WHERE approval_id = ?",
            (approval_id,),
        )
        if not rows:
            raise UnknownPolicyError(approval_id)
        row = rows[0]
        return ApprovalRequest(
            approval_id=str(row["approval_id"]),
            policy=_load_policy(str(row["policy"])),
            deadline=(str(row["deadline"]) if row["deadline"] is not None else None),
        )

    def record(self, decision: ApprovalDecision) -> None:
        affected = self._store.execute(
            f"INSERT INTO {self._decisions} (approval_id, approver, decision, reason, at)"
            " SELECT ?, ?, ?, ?, ?"
            f" WHERE NOT EXISTS (SELECT 1 FROM {self._decisions}"
            " WHERE approval_id = ? AND approver = ?)",
            (
                decision.approval_id,
                decision.approver,
                decision.decision.value,
                decision.reason,
                decision.at,
                decision.approval_id,
                decision.approver,
            ),
        )
        if affected == 0:
            raise DuplicateDecisionError(decision.approval_id, decision.approver)

    def decisions_of(self, approval_id: str) -> Sequence[ApprovalDecision]:
        rows = self._store.query(
            f"SELECT approval_id, approver, decision, reason, at FROM {self._decisions}"
            " WHERE approval_id = ? ORDER BY seq",
            (approval_id,),
        )
        return tuple(
            ApprovalDecision(
                approval_id=str(row["approval_id"]),
                approver=str(row["approver"]),
                decision=Decision(str(row["decision"])),
                reason=str(row["reason"] or ""),
                at=str(row["at"]),
            )
            for row in rows
        )

    def clear(self) -> None:
        self._store.execute(f"DELETE FROM {self._decisions}")
        self._store.execute(f"DELETE FROM {self._requests}")
