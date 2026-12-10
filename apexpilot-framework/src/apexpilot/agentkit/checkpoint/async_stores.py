"""检查点与审批的异步存储。

`stores.py` 的协议与实现都是同步的：`RelationalStore.execute` 直接返回行数。宿主如果
已经有异步连接池（SQLAlchemy async engine、aiomysql、asyncpg），把同步实现塞进事件循环
就是在循环里做同步 IO —— 单机单会话无感，多会话并发时一个慢查询卡住所有对话。

本模块给同一套语义提供异步版本：

- :class:`AsyncCheckpointStore` / :class:`AsyncInterruptStore` —— 协议，方法一一对应
- :class:`AsyncMemoryCheckpointStore` / :class:`AsyncMemoryInterruptStore` —— 进程内实现，
  内部复用同步实现，语义天然一致
- :class:`AsyncSqlCheckpointStore` / :class:`AsyncSqlInterruptStore` —— 只依赖
  ``kernel.AsyncRelationalStore``，SQL 与同步版逐字相同

两套实现并存是刻意的：同步宿主（脚本、测试、CLI）不该被迫起事件循环，异步宿主（服务端）
不该被迫在循环里阻塞。用哪套由构造 :class:`~apexpilot.agentkit.engine.Engine` 还是
:class:`~apexpilot.agentkit.engine.AsyncEngine` 决定，不在运行期判断。
"""

from __future__ import annotations

from typing import Callable, Protocol, runtime_checkable

from ...kernel.storage import AsyncRelationalStore
from .errors import (
    AlreadyResolvedError,
    AlreadyResumedError,
    CheckpointError,
    MissingCheckpointError,
    UnknownApprovalError,
    UnknownThreadError,
)
from .models import Checkpoint, InterruptStatus, PendingInterrupt, utc_now
from .stores import (
    MemoryCheckpointStore,
    MemoryInterruptStore,
    _dump_json,
    _row_to_checkpoint,
    _row_to_interrupt,
)

__all__ = (
    "AsyncCheckpointStore",
    "AsyncInterruptStore",
    "AsyncPrunableCheckpointStore",
    "AsyncMemoryCheckpointStore",
    "AsyncMemoryInterruptStore",
    "AsyncSqlCheckpointStore",
    "AsyncSqlInterruptStore",
)


@runtime_checkable
class AsyncCheckpointStore(Protocol):
    """检查点存储（异步）。语义与 :class:`~.stores.CheckpointStore` 逐条相同。"""

    async def save(self, checkpoint: Checkpoint) -> None:
        """写入一个检查点版本；线程内版本号必须递增且不可覆盖。"""
        ...  # pragma: no cover - 协议声明

    async def load(self, thread_id: str, version: int) -> Checkpoint:
        """读取指定版本；不存在时抛 ``MissingCheckpointError``。"""
        ...  # pragma: no cover - 协议声明

    async def latest(self, thread_id: str) -> Checkpoint:
        """读取最新版本；线程不存在时抛 ``UnknownThreadError``。"""
        ...  # pragma: no cover - 协议声明


@runtime_checkable
class AsyncPrunableCheckpointStore(Protocol):
    """支持按线程保留最近若干版本的异步检查点存储。"""

    async def prune(
        self,
        keep_per_thread: int = 10,
        *,
        protected: Callable[[str, int], bool] | None = None,
    ) -> int:
        """清理旧版本，返回删除条数。"""
        ...  # pragma: no cover - 协议声明


@runtime_checkable
class AsyncInterruptStore(Protocol):
    """审批记录存储（异步）。语义与 :class:`~.stores.InterruptStore` 逐条相同。"""

    async def create(self, record: PendingInterrupt) -> None: ...

    async def get(self, approval_id: str) -> PendingInterrupt: ...

    async def resolve(
        self,
        approval_id: str,
        status: InterruptStatus,
        *,
        by: str,
        reason: str = "",
    ) -> PendingInterrupt: ...

    async def mark_resumed(
        self, approval_id: str, *, at: str | None = None
    ) -> PendingInterrupt: ...

    async def pending(self, thread_id: str | None = None) -> tuple[PendingInterrupt, ...]: ...


class AsyncMemoryCheckpointStore:
    """进程内检查点存储：包装同步实现，只把调用变成 ``await``。"""

    def __init__(self) -> None:
        self._inner = MemoryCheckpointStore()

    @property
    def table(self) -> str:
        return "memory"

    async def save(self, checkpoint: Checkpoint) -> None:
        self._inner.save(checkpoint)

    async def load(self, thread_id: str, version: int) -> Checkpoint:
        return self._inner.load(thread_id, version)

    async def latest(self, thread_id: str) -> Checkpoint:
        return self._inner.latest(thread_id)

    def history(self, thread_id: str) -> tuple[Checkpoint, ...]:
        return self._inner.history(thread_id)

    async def prune(
        self,
        keep_per_thread: int = 10,
        *,
        protected: Callable[[str, int], bool] | None = None,
    ) -> int:
        return self._inner.prune(keep_per_thread, protected=protected)

    def clear(self) -> None:
        self._inner.clear()


class AsyncMemoryInterruptStore:
    """进程内审批存储：包装同步实现。"""

    def __init__(self) -> None:
        self._inner = MemoryInterruptStore()

    @property
    def table(self) -> str:
        return "memory"

    async def create(self, record: PendingInterrupt) -> None:
        self._inner.create(record)

    async def get(self, approval_id: str) -> PendingInterrupt:
        return self._inner.get(approval_id)

    async def resolve(
        self,
        approval_id: str,
        status: InterruptStatus,
        *,
        by: str,
        reason: str = "",
    ) -> PendingInterrupt:
        return self._inner.resolve(approval_id, status, by=by, reason=reason)

    async def mark_resumed(self, approval_id: str, *, at: str | None = None) -> PendingInterrupt:
        return self._inner.mark_resumed(approval_id, at=at)

    async def pending(self, thread_id: str | None = None) -> tuple[PendingInterrupt, ...]:
        return self._inner.pending(thread_id)

    def all_records(self) -> tuple[PendingInterrupt, ...]:
        return self._inner.all_records()

    def clear(self) -> None:
        self._inner.clear()


class AsyncSqlCheckpointStore:
    """关系库实现（异步）。

    SQL 与 :class:`~.stores.SqlCheckpointStore` 逐字相同，只把 ``execute`` / ``query``
    换成 ``await``。两套实现保持一致靠测试兜底：同一批操作走两套 store，结果必须相同。
    """

    def __init__(
        self,
        store: AsyncRelationalStore,
        *,
        table_prefix: str = "agentkit",
    ) -> None:
        if not isinstance(table_prefix, str) or not table_prefix.strip():
            raise ValueError(f"table_prefix 必须是非空字符串，当前为 {table_prefix!r}")
        self._store = store
        self._table = f"{table_prefix.strip()}_checkpoints"
        self._schema_ready = False

    @property
    def table(self) -> str:
        return self._table

    async def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        await self._store.execute(
            f"CREATE TABLE IF NOT EXISTS {self._table} ("
            " thread_id VARCHAR(128) NOT NULL,"
            " version INTEGER NOT NULL,"
            " stack TEXT NOT NULL,"
            " state TEXT NOT NULL,"
            " created_at VARCHAR(64) NOT NULL,"
            " event_offset INTEGER NOT NULL DEFAULT -1,"
            " PRIMARY KEY (thread_id, version)"
            ")"
        )
        self._schema_ready = True

    async def save(self, checkpoint: Checkpoint) -> None:
        await self.ensure_schema()
        affected = await self._store.execute(
            f"INSERT INTO {self._table}"
            " (thread_id, version, stack, state, created_at, event_offset)"
            " SELECT ?, ?, ?, ?, ?, ?"
            f" WHERE NOT EXISTS (SELECT 1 FROM {self._table}"
            " WHERE thread_id = ? AND version = ?)",
            (
                checkpoint.thread_id,
                checkpoint.version,
                _dump_json([dict(frame) for frame in checkpoint.stack], "stack"),
                _dump_json(dict(checkpoint.state), "state"),
                checkpoint.created_at,
                checkpoint.event_offset,
                checkpoint.thread_id,
                checkpoint.version,
            ),
        )
        if affected == 0:
            raise CheckpointError(
                f"线程 {checkpoint.thread_id!r} 的检查点 v{checkpoint.version} 已存在"
                "（版本号必须唯一，不能覆盖历史）"
            )

    async def load(self, thread_id: str, version: int) -> Checkpoint:
        await self.ensure_schema()
        rows = await self._store.query(
            f"SELECT * FROM {self._table} WHERE thread_id = ? AND version = ?",
            (thread_id, version),
        )
        if not rows:
            raise MissingCheckpointError(thread_id, version)
        return _row_to_checkpoint(rows[0])

    async def latest(self, thread_id: str) -> Checkpoint:
        await self.ensure_schema()
        rows = await self._store.query(
            f"SELECT * FROM {self._table} WHERE thread_id = ? ORDER BY version DESC LIMIT 1",
            (thread_id,),
        )
        if not rows:
            raise UnknownThreadError(thread_id)
        return _row_to_checkpoint(rows[0])

    async def history(self, thread_id: str) -> tuple[Checkpoint, ...]:
        await self.ensure_schema()
        rows = await self._store.query(
            f"SELECT * FROM {self._table} WHERE thread_id = ? ORDER BY version",
            (thread_id,),
        )
        return tuple(_row_to_checkpoint(row) for row in rows)

    async def prune(
        self,
        keep_per_thread: int = 10,
        *,
        protected: Callable[[str, int], bool] | None = None,
    ) -> int:
        if keep_per_thread < 1:
            raise ValueError(
                f"keep_per_thread 至少为 1，当前为 {keep_per_thread}："
                "保留 0 个会让 latest() 找不到任何版本，等于把线程删了"
            )
        await self.ensure_schema()
        threads = await self._store.query(f"SELECT DISTINCT thread_id FROM {self._table}")
        removed = 0
        for row in threads:
            thread_id = str(row["thread_id"])
            boundary = await self._store.query(
                f"SELECT version FROM {self._table} WHERE thread_id = ?"
                " ORDER BY version DESC LIMIT 1 OFFSET ?",
                (thread_id, keep_per_thread - 1),
            )
            if not boundary:
                continue
            cutoff = int(boundary[0]["version"])
            candidates = await self._store.query(
                f"SELECT version FROM {self._table} WHERE thread_id = ? AND version < ?",
                (thread_id, cutoff),
            )
            for item in candidates:
                version = int(item["version"])
                if protected is not None and protected(thread_id, version):
                    continue
                removed += await self._store.execute(
                    f"DELETE FROM {self._table} WHERE thread_id = ? AND version = ?",
                    (thread_id, version),
                )
        return removed

    async def clear(self) -> None:
        await self.ensure_schema()
        await self._store.execute(f"DELETE FROM {self._table}")


class AsyncSqlInterruptStore:
    """审批记录的关系库实现（异步）。语义同 :class:`~.stores.SqlInterruptStore`。"""

    def __init__(
        self,
        store: AsyncRelationalStore,
        *,
        table_prefix: str = "agentkit",
    ) -> None:
        if not isinstance(table_prefix, str) or not table_prefix.strip():
            raise ValueError(f"table_prefix 必须是非空字符串，当前为 {table_prefix!r}")
        self._store = store
        self._table = f"{table_prefix.strip()}_interrupts"
        self._schema_ready = False

    @property
    def table(self) -> str:
        return self._table

    async def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        await self._store.execute(
            f"CREATE TABLE IF NOT EXISTS {self._table} ("
            " approval_id VARCHAR(128) PRIMARY KEY,"
            " thread_id VARCHAR(128) NOT NULL,"
            " checkpoint_version INTEGER NOT NULL,"
            " node_id VARCHAR(128) NOT NULL,"
            " request VARCHAR(255) NOT NULL,"
            " payload TEXT NOT NULL,"
            " status VARCHAR(32) NOT NULL,"
            " deadline VARCHAR(64),"
            " assigned_to VARCHAR(128),"
            " resolved_at VARCHAR(64),"
            " resolved_by VARCHAR(128),"
            " reason VARCHAR(255) NOT NULL DEFAULT '',"
            " resumed_at VARCHAR(64)"
            ")"
        )
        self._schema_ready = True

    async def create(self, record: PendingInterrupt) -> None:
        await self.ensure_schema()
        affected = await self._store.execute(
            f"INSERT INTO {self._table}"
            " (approval_id, thread_id, checkpoint_version, node_id, request, payload,"
            "  status, deadline, assigned_to, resolved_at, resolved_by, reason, resumed_at)"
            " SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?"
            f" WHERE NOT EXISTS (SELECT 1 FROM {self._table} WHERE approval_id = ?)",
            (
                record.approval_id,
                record.thread_id,
                record.checkpoint_version,
                record.node_id,
                record.request,
                _dump_json(dict(record.payload), "payload"),
                record.status.value,
                record.deadline,
                record.assigned_to,
                record.resolved_at,
                record.resolved_by,
                record.reason,
                record.resumed_at,
                record.approval_id,
            ),
        )
        if affected == 0:
            raise CheckpointError(f"审批 {record.approval_id!r} 已存在，不能重复创建")

    async def get(self, approval_id: str) -> PendingInterrupt:
        await self.ensure_schema()
        rows = await self._store.query(
            f"SELECT * FROM {self._table} WHERE approval_id = ?", (approval_id,)
        )
        if not rows:
            raise UnknownApprovalError(approval_id)
        return _row_to_interrupt(rows[0])

    async def resolve(
        self,
        approval_id: str,
        status: InterruptStatus,
        *,
        by: str,
        reason: str = "",
    ) -> PendingInterrupt:
        current = await self.get(approval_id)
        if current.is_terminal:
            raise AlreadyResolvedError(approval_id, current.status, current.resolved_by)

        resolved_at = utc_now()
        affected = await self._store.execute(
            f"UPDATE {self._table}"
            " SET status = ?, resolved_at = ?, resolved_by = ?, reason = ?"
            " WHERE approval_id = ? AND status = ?",
            (status.value, resolved_at, by, reason, approval_id, InterruptStatus.PENDING.value),
        )
        if affected == 0:
            latest = await self.get(approval_id)
            raise AlreadyResolvedError(approval_id, latest.status, latest.resolved_by)
        return await self.get(approval_id)

    async def mark_resumed(self, approval_id: str, *, at: str | None = None) -> PendingInterrupt:
        current = await self.get(approval_id)
        if current.is_consumed:
            raise AlreadyResumedError(approval_id, current.resumed_at or "")
        resumed_at = at or utc_now()
        affected = await self._store.execute(
            f"UPDATE {self._table} SET resumed_at = ?"
            " WHERE approval_id = ? AND resumed_at IS NULL",
            (resumed_at, approval_id),
        )
        if affected == 0:
            latest = await self.get(approval_id)
            raise AlreadyResumedError(approval_id, latest.resumed_at or "")
        return await self.get(approval_id)

    async def pending(self, thread_id: str | None = None) -> tuple[PendingInterrupt, ...]:
        await self.ensure_schema()
        if thread_id is None:
            rows = await self._store.query(
                f"SELECT * FROM {self._table} WHERE status = ?"
                " ORDER BY thread_id, approval_id",
                (InterruptStatus.PENDING.value,),
            )
        else:
            rows = await self._store.query(
                f"SELECT * FROM {self._table} WHERE status = ? AND thread_id = ?"
                " ORDER BY thread_id, approval_id",
                (InterruptStatus.PENDING.value, thread_id),
            )
        return tuple(_row_to_interrupt(row) for row in rows)

    async def all_records(self) -> tuple[PendingInterrupt, ...]:
        await self.ensure_schema()
        rows = await self._store.query(f"SELECT * FROM {self._table} ORDER BY approval_id")
        return tuple(_row_to_interrupt(row) for row in rows)

    async def clear(self) -> None:
        await self.ensure_schema()
        await self._store.execute(f"DELETE FROM {self._table}")
