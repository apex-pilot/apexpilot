"""审批策略与投票的存储（异步）。

``stores.py`` 的实现都是同步的（``RelationalStore.execute`` 直接返回行数）。宿主如果已经
有异步连接池（SQLAlchemy async engine、aiomysql、asyncpg），把同步实现塞进事件循环就是在
循环里做同步 IO —— 单机单会话无感，多会话并发时一个慢查询卡住所有对话。

本模块给同一套语义提供异步版本：

- :class:`AsyncApprovalStore` —— 协议，方法一一对应
- :class:`AsyncMemoryApprovalStore` —— 进程内实现，内部复用同步实现，语义天然一致
- :class:`AsyncSqlApprovalStore` —— 只依赖 ``kernel.AsyncRelationalStore``，
  SQL 与同步版逐字相同

两套并存是刻意的：同步宿主（脚本、测试、CLI）不该被迫起事件循环，异步宿主（服务端）
不该被迫在循环里阻塞。用哪套由构造处决定，不在运行期判断。
"""

from __future__ import annotations

from typing import Protocol, Sequence, runtime_checkable

from ...kernel.storage import AsyncRelationalStore
from .errors import DuplicateDecisionError, UnknownPolicyError
from .models import ApprovalDecision, ApprovalRequest, Decision
from .stores import MemoryApprovalStore, _dump_policy, _load_policy

__all__ = ("AsyncApprovalStore", "AsyncMemoryApprovalStore", "AsyncSqlApprovalStore")


@runtime_checkable
class AsyncApprovalStore(Protocol):
    """策略与投票的存储（异步）。语义与 :class:`~.stores.ApprovalStore` 逐条相同。"""

    async def attach(self, request: ApprovalRequest) -> None:
        """挂上策略。同一个 ``approval_id`` 重复挂会覆盖。"""
        ...  # pragma: no cover - 协议声明

    async def has_request(self, approval_id: str) -> bool:
        """是否已挂策略。"""
        ...  # pragma: no cover - 协议声明

    async def request_of(self, approval_id: str) -> ApprovalRequest:
        """取策略；没挂时抛 :class:`UnknownPolicyError`。"""
        ...  # pragma: no cover - 协议声明

    async def record(self, decision: ApprovalDecision) -> None:
        """**原子**追加一张票。同一 ``approver`` 重复投抛 :class:`DuplicateDecisionError`。"""
        ...  # pragma: no cover - 协议声明

    async def decisions_of(self, approval_id: str) -> Sequence[ApprovalDecision]:
        """按投票先后返回全部票。"""
        ...  # pragma: no cover - 协议声明


class AsyncMemoryApprovalStore:
    """进程内审批策略存储：包装同步实现。"""

    def __init__(self) -> None:
        self._inner = MemoryApprovalStore()

    async def attach(self, request: ApprovalRequest) -> None:
        self._inner.attach(request)

    async def has_request(self, approval_id: str) -> bool:
        return self._inner.has_request(approval_id)

    async def request_of(self, approval_id: str) -> ApprovalRequest:
        return self._inner.request_of(approval_id)

    async def record(self, decision: ApprovalDecision) -> None:
        self._inner.record(decision)

    async def decisions_of(self, approval_id: str) -> Sequence[ApprovalDecision]:
        return self._inner.decisions_of(approval_id)

    def clear(self) -> None:
        self._inner.clear()


class AsyncSqlApprovalStore:
    """审批策略与投票的关系库实现（异步）。语义同 :class:`~.stores.SqlApprovalStore`。"""

    def __init__(
        self,
        store: AsyncRelationalStore,
        *,
        table_prefix: str = "agentkit",
    ) -> None:
        if not isinstance(table_prefix, str) or not table_prefix.strip():
            raise ValueError(f"table_prefix 必须是非空字符串，当前为 {table_prefix!r}")
        self._store = store
        prefix = table_prefix.strip()
        self._requests = f"{prefix}_approval_requests"
        self._decisions = f"{prefix}_approval_decisions"
        self._schema_ready = False

    @property
    def requests_table(self) -> str:
        return self._requests

    @property
    def decisions_table(self) -> str:
        return self._decisions

    async def ensure_schema(self) -> None:
        """建表。构造期做不到（同步构造器里没法 ``await``），故每个入口先调它一次。"""
        if self._schema_ready:
            return
        await self._store.execute(
            f"CREATE TABLE IF NOT EXISTS {self._requests} ("
            " approval_id VARCHAR(128) PRIMARY KEY,"
            " policy TEXT NOT NULL,"
            " deadline VARCHAR(64)"
            ")"
        )
        await self._store.execute(
            f"CREATE TABLE IF NOT EXISTS {self._decisions} ("
            " seq INTEGER PRIMARY KEY AUTOINCREMENT,"
            " approval_id VARCHAR(128) NOT NULL,"
            " approver VARCHAR(128) NOT NULL,"
            " decision VARCHAR(16) NOT NULL,"
            " reason VARCHAR(255) NOT NULL DEFAULT '',"
            " at VARCHAR(64) NOT NULL,"
            " UNIQUE (approval_id, approver)"
            ")"
        )
        self._schema_ready = True

    async def attach(self, request: ApprovalRequest) -> None:
        """覆盖式挂载：删与插在同一事务里，避免「删掉了但没插上」让审批裸奔。"""
        await self.ensure_schema()
        async with self._store.transaction():
            await self._store.execute(
                f"DELETE FROM {self._requests} WHERE approval_id = ?",
                (request.approval_id,),
            )
            await self._store.execute(
                f"INSERT INTO {self._requests} (approval_id, policy, deadline) VALUES (?, ?, ?)",
                (request.approval_id, _dump_policy(request.policy), request.deadline),
            )

    async def has_request(self, approval_id: str) -> bool:
        await self.ensure_schema()
        rows = await self._store.query(
            f"SELECT 1 AS hit FROM {self._requests} WHERE approval_id = ?", (approval_id,)
        )
        return bool(rows)

    async def request_of(self, approval_id: str) -> ApprovalRequest:
        await self.ensure_schema()
        rows = await self._store.query(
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

    async def record(self, decision: ApprovalDecision) -> None:
        """查重与插入在同一条语句里完成——先 SELECT 再 INSERT 的话，两个并发
        请求能同时看到「没人投过」。"""
        await self.ensure_schema()
        affected = await self._store.execute(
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

    async def decisions_of(self, approval_id: str) -> Sequence[ApprovalDecision]:
        await self.ensure_schema()
        rows = await self._store.query(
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

    async def clear(self) -> None:
        await self.ensure_schema()
        await self._store.execute(f"DELETE FROM {self._decisions}")
        await self._store.execute(f"DELETE FROM {self._requests}")
