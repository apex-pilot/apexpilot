"""检查点与审批的存储：协议、内存实现、恢复编排。

**为什么两套存储要一起提供**：恢复必须同时读「图跑到哪」和「审批到没到」，
任何一方缺失都恢复不了。把它们拆成两套 API 但提供一个组合入口
:func:`plan_resume`，调用方就不用自己拼装顺序和校验。
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from typing import Any, Callable, Protocol, runtime_checkable

from ...kernel import RelationalStore
from .errors import (
    AlreadyResolvedError,
    AlreadyResumedError,
    CannotResumeError,
    CheckpointError,
    MissingCheckpointError,
    StaleInterruptError,
    UnknownApprovalError,
    UnknownThreadError,
)
from .models import Checkpoint, InterruptStatus, PendingInterrupt, utc_now

__all__ = (
    "CheckpointStore",
    "InterruptStore",
    "MemoryCheckpointStore",
    "MemoryInterruptStore",
    "SqlCheckpointStore",
    "SqlInterruptStore",
    "PrunableCheckpointStore",
    "ResumePlan",
    "plan_resume",
    "prune_with_interrupts",
)


# ---------------------------------------------------------------- 协议
@runtime_checkable
class CheckpointStore(Protocol):
    """检查点存储。版本号在同一 ``thread_id`` 内单调递增、不可重复。"""

    def save(self, checkpoint: Checkpoint) -> None:
        """写入一个新版本；版本已存在时报错（不做静默覆盖）。"""

    def load(self, thread_id: str, version: int) -> Checkpoint:
        """按版本取；不存在抛 :class:`MissingCheckpointError`。"""

    def latest(self, thread_id: str) -> Checkpoint:
        """取该线程最新的一个版本；没有抛 :class:`UnknownThreadError`。"""


@runtime_checkable
class PrunableCheckpointStore(Protocol):
    """能按保留数清理历史的检查点存储。

    独立于 ``CheckpointStore`` 而不是给它加一个方法：宿主可能实现只写不删的
    存储（比如把检查点归档到对象存储），强行要求 ``prune`` 会让它无法满足协议。
    调用方按需 ``isinstance(store, PrunableCheckpointStore)`` 判断能力。

    ``protected`` 是「这一版不许删」的判定。清理绝不能只看版本新旧——恢复一次
    待审批的中断时，要按 ``checkpoint_version`` 把检查点读回来，那个版本被清掉
    就等于把一条正常审批弄坏了。
    """

    def prune(
        self,
        keep_per_thread: int = 10,
        *,
        protected: Callable[[str, int], bool] | None = None,
    ) -> int: ...


@runtime_checkable
class InterruptStore(Protocol):
    """审批记录存储。``resolve`` 必须是原子的。"""

    def create(self, record: PendingInterrupt) -> None: ...

    def get(self, approval_id: str) -> PendingInterrupt: ...

    def resolve(
        self,
        approval_id: str,
        status: InterruptStatus,
        *,
        by: str,
        reason: str = "",
    ) -> PendingInterrupt:
        """把 ``pending`` 迁到终态。**已被处理时抛 AlreadyResolvedError**。"""

    def mark_resumed(self, approval_id: str, *, at: str | None = None) -> PendingInterrupt:
        """**原子认领**：把审批标记为「已被某个执行者消费」。

        必须是条件更新（未消费才写得进去）：两个执行者同时拿同一个批准恢复，
        只有一个能成功，另一个收到 :class:`AlreadyResumedError`。先查再写不行——
        默认隔离级别下两边都能读到「未消费」。

        为什么消费在执行**开始**而不是结束：审批授权的是一次副作用，执行失败
        也不该让同一个批准再去执行第二次。要重试就重新走审批。
        """

    def pending(self, thread_id: str | None = None) -> tuple[PendingInterrupt, ...]:
        """跨线程列出待处理——这就是「独立表」换来的那个视图。"""


# ---------------------------------------------------------------- 内存实现
class MemoryCheckpointStore:
    """进程内实现。用于测试与单机模式；生产应换关系库实现。"""

    __slots__ = ("_lock", "_by_thread")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_thread: dict[str, dict[int, Checkpoint]] = {}

    def save(self, checkpoint: Checkpoint) -> None:
        with self._lock:
            versions = self._by_thread.setdefault(checkpoint.thread_id, {})
            if checkpoint.version in versions:
                raise CheckpointError(
                    f"线程 {checkpoint.thread_id!r} 的检查点 v{checkpoint.version} 已存在"
                    "（版本号必须唯一，不能覆盖历史）"
                )
            versions[checkpoint.version] = checkpoint

    def load(self, thread_id: str, version: int) -> Checkpoint:
        with self._lock:
            versions = self._by_thread.get(thread_id) or {}
            found = versions.get(version)
        if found is None:
            raise MissingCheckpointError(thread_id, version)
        return found

    def latest(self, thread_id: str) -> Checkpoint:
        with self._lock:
            versions = self._by_thread.get(thread_id) or {}
            if not versions:
                raise UnknownThreadError(thread_id)
            best = versions[max(versions)]
        return best

    def history(self, thread_id: str) -> tuple[Checkpoint, ...]:
        with self._lock:
            versions = self._by_thread.get(thread_id) or {}
            ordered = tuple(versions[key] for key in sorted(versions))
        return ordered

    def prune(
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
        removed = 0
        with self._lock:
            for thread_id, versions in list(self._by_thread.items()):
                if len(versions) <= keep_per_thread:
                    continue
                ordered = sorted(versions)
                keep = set(ordered[-keep_per_thread:])
                for version in ordered:
                    if version in keep:
                        continue
                    if protected is not None and protected(thread_id, version):
                        continue
                    del versions[version]
                    removed += 1
                if not versions:
                    del self._by_thread[thread_id]
        return removed

    def clear(self) -> None:
        with self._lock:
            self._by_thread.clear()


class MemoryInterruptStore:
    """进程内实现。``resolve`` 用锁保证「多人同时批，只有一个成功」。"""

    __slots__ = ("_lock", "_records")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: dict[str, PendingInterrupt] = {}

    def create(self, record: PendingInterrupt) -> None:
        with self._lock:
            if record.approval_id in self._records:
                raise CheckpointError(f"审批 {record.approval_id!r} 已存在，不能重复创建")
            self._records[record.approval_id] = record

    def get(self, approval_id: str) -> PendingInterrupt:
        with self._lock:
            found = self._records.get(approval_id)
        if found is None:
            raise UnknownApprovalError(approval_id)
        return found

    def resolve(
        self,
        approval_id: str,
        status: InterruptStatus,
        *,
        by: str,
        reason: str = "",
    ) -> PendingInterrupt:
        with self._lock:
            current = self._records.get(approval_id)
            if current is None:
                raise UnknownApprovalError(approval_id)
            if current.is_terminal:
                raise AlreadyResolvedError(approval_id, current.status, current.resolved_by)
            updated = current.resolved(status, by=by, reason=reason)
            self._records[approval_id] = updated
        return updated

    def mark_resumed(self, approval_id: str, *, at: str | None = None) -> PendingInterrupt:
        with self._lock:
            current = self._records.get(approval_id)
            if current is None:
                raise UnknownApprovalError(approval_id)
            if current.is_consumed:
                raise AlreadyResumedError(approval_id, current.resumed_at or "")
            updated = current.consumed(at=at)
            self._records[approval_id] = updated
        return updated

    def pending(self, thread_id: str | None = None) -> tuple[PendingInterrupt, ...]:
        with self._lock:
            items = [
                record
                for record in self._records.values()
                if record.status is InterruptStatus.PENDING
                and (thread_id is None or record.thread_id == thread_id)
            ]
        return tuple(sorted(items, key=lambda record: (record.thread_id, record.approval_id)))

    def all_records(self) -> tuple[PendingInterrupt, ...]:
        """含终态的全量视图，用于审计与调试。"""
        with self._lock:
            return tuple(self._records.values())

    def clear(self) -> None:
        with self._lock:
            self._records.clear()


# ---------------------------------------------------------------- 关系库实现
def _dump_json(value: Any, field: str) -> str:
    """把状态存成 JSON 文本。

    序列化失败要立刻报错并指出字段：静默 ``default=str`` 会把不可还原的对象
    悄悄变成字符串，恢复时得到一个**看起来正常但内容已经错了**的状态。
    """
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise CheckpointError(
            f"{field} 无法序列化为 JSON（检查是否混入了非 JSON 类型）：{exc}"
        ) from exc


def _load_json(text: str, field: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError) as exc:
        raise CheckpointError(f"{field} 的存储内容不是合法 JSON：{exc}") from exc


class SqlCheckpointStore:
    """关系库实现。

    只依赖 ``kernel.RelationalStore`` 的三个动作（``execute`` / ``query`` /
    ``transaction``），不 import 任何数据库驱动。表名带前缀，便于同一个库里按
    「app 实例即租户」分表。

    **版本号不可覆盖**：``save`` 用 ``INSERT ... WHERE NOT EXISTS`` 而不是
    ``INSERT OR REPLACE``——后者是 SQLite 扩展语法，换 Postgres 就要改实现，
    违背「只认协议」的初衷；更重要的是检查点覆盖会让 fencing token 失效。
    """

    def __init__(self, store: RelationalStore, *, table_prefix: str = "agentkit") -> None:
        if not isinstance(table_prefix, str) or not table_prefix.strip():
            raise ValueError(f"table_prefix 必须是非空字符串，当前为 {table_prefix!r}")
        self._store = store
        self._table = f"{table_prefix.strip()}_checkpoints"
        self._ensure_schema()

    @property
    def table(self) -> str:
        return self._table

    def _ensure_schema(self) -> None:
        self._store.execute(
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

    def save(self, checkpoint: Checkpoint) -> None:
        affected = self._store.execute(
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

    def load(self, thread_id: str, version: int) -> Checkpoint:
        rows = self._store.query(
            f"SELECT * FROM {self._table} WHERE thread_id = ? AND version = ?",
            (thread_id, version),
        )
        if not rows:
            raise MissingCheckpointError(thread_id, version)
        return _row_to_checkpoint(rows[0])

    def latest(self, thread_id: str) -> Checkpoint:
        rows = self._store.query(
            f"SELECT * FROM {self._table} WHERE thread_id = ? ORDER BY version DESC LIMIT 1",
            (thread_id,),
        )
        if not rows:
            raise UnknownThreadError(thread_id)
        return _row_to_checkpoint(rows[0])

    def history(self, thread_id: str) -> tuple[Checkpoint, ...]:
        rows = self._store.query(
            f"SELECT * FROM {self._table} WHERE thread_id = ? ORDER BY version",
            (thread_id,),
        )
        return tuple(_row_to_checkpoint(row) for row in rows)

    def prune(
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
        threads = self._store.query(f"SELECT DISTINCT thread_id FROM {self._table}")
        removed = 0
        for row in threads:
            thread_id = str(row["thread_id"])
            # 分界点：倒序第 keep_per_thread 个版本的号；它和更新的都保留
            boundary = self._store.query(
                f"SELECT version FROM {self._table} WHERE thread_id = ?"
                " ORDER BY version DESC LIMIT 1 OFFSET ?",
                (thread_id, keep_per_thread - 1),
            )
            if not boundary:
                continue  # 该线程版本数不足 keep_per_thread，一个都不删
            cutoff = int(boundary[0]["version"])
            candidates = self._store.query(
                f"SELECT version FROM {self._table} WHERE thread_id = ? AND version < ?",
                (thread_id, cutoff),
            )
            for item in candidates:
                version = int(item["version"])
                if protected is not None and protected(thread_id, version):
                    continue
                removed += self._store.execute(
                    f"DELETE FROM {self._table} WHERE thread_id = ? AND version = ?",
                    (thread_id, version),
                )
        return removed

    def clear(self) -> None:
        self._store.execute(f"DELETE FROM {self._table}")


def _row_to_checkpoint(row: Any) -> Checkpoint:
    stack = _load_json(str(row["stack"]), "stack")
    state = _load_json(str(row["state"]), "state")
    return Checkpoint(
        thread_id=str(row["thread_id"]),
        version=int(row["version"]),
        stack=tuple(stack),
        state=state,
        created_at=str(row["created_at"]),
        event_offset=int(row["event_offset"]),
    )


class SqlInterruptStore:
    """关系库实现。

    ``resolve`` 的原子性靠 **条件更新**：``UPDATE ... WHERE status = 'pending'``，
    行数为 0 就说明有人先处理了。这比「先查再改」可靠——后者在默认隔离级别下
    两个请求能同时读到 pending。
    """

    def __init__(self, store: RelationalStore, *, table_prefix: str = "agentkit") -> None:
        if not isinstance(table_prefix, str) or not table_prefix.strip():
            raise ValueError(f"table_prefix 必须是非空字符串，当前为 {table_prefix!r}")
        self._store = store
        self._table = f"{table_prefix.strip()}_interrupts"
        self._ensure_schema()

    @property
    def table(self) -> str:
        return self._table

    def _ensure_schema(self) -> None:
        self._store.execute(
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

    def create(self, record: PendingInterrupt) -> None:
        affected = self._store.execute(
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

    def get(self, approval_id: str) -> PendingInterrupt:
        rows = self._store.query(
            f"SELECT * FROM {self._table} WHERE approval_id = ?", (approval_id,)
        )
        if not rows:
            raise UnknownApprovalError(approval_id)
        return _row_to_interrupt(rows[0])

    def resolve(
        self,
        approval_id: str,
        status: InterruptStatus,
        *,
        by: str,
        reason: str = "",
    ) -> PendingInterrupt:
        current = self.get(approval_id)
        if current.is_terminal:
            raise AlreadyResolvedError(approval_id, current.status, current.resolved_by)

        resolved_at = utc_now()
        affected = self._store.execute(
            f"UPDATE {self._table}"
            " SET status = ?, resolved_at = ?, resolved_by = ?, reason = ?"
            " WHERE approval_id = ? AND status = ?",
            (status.value, resolved_at, by, reason, approval_id, InterruptStatus.PENDING.value),
        )
        if affected == 0:
            # 读完到写之间被人抢先了：重新读一次，如实报冲突而不是假装成功
            latest = self.get(approval_id)
            raise AlreadyResolvedError(approval_id, latest.status, latest.resolved_by)
        return self.get(approval_id)

    def mark_resumed(self, approval_id: str, *, at: str | None = None) -> PendingInterrupt:
        current = self.get(approval_id)
        if current.is_consumed:
            raise AlreadyResumedError(approval_id, current.resumed_at or "")
        resumed_at = at or utc_now()
        affected = self._store.execute(
            f"UPDATE {self._table} SET resumed_at = ?"
            " WHERE approval_id = ? AND resumed_at IS NULL",
            (resumed_at, approval_id),
        )
        if affected == 0:
            # 读完到写之间被人抢先认领了：如实报冲突，而不是两个都执行
            latest = self.get(approval_id)
            raise AlreadyResumedError(approval_id, latest.resumed_at or "")
        return self.get(approval_id)

    def pending(self, thread_id: str | None = None) -> tuple[PendingInterrupt, ...]:
        if thread_id is None:
            rows = self._store.query(
                f"SELECT * FROM {self._table} WHERE status = ?"
                " ORDER BY thread_id, approval_id",
                (InterruptStatus.PENDING.value,),
            )
        else:
            rows = self._store.query(
                f"SELECT * FROM {self._table} WHERE status = ? AND thread_id = ?"
                " ORDER BY thread_id, approval_id",
                (InterruptStatus.PENDING.value, thread_id),
            )
        return tuple(_row_to_interrupt(row) for row in rows)

    def all_records(self) -> tuple[PendingInterrupt, ...]:
        rows = self._store.query(f"SELECT * FROM {self._table} ORDER BY approval_id")
        return tuple(_row_to_interrupt(row) for row in rows)

    def clear(self) -> None:
        self._store.execute(f"DELETE FROM {self._table}")


def _column(row: Any, name: str) -> str | None:
    """安全读一列：老表没有该列时返回 ``None`` 而不是 KeyError。"""
    try:
        keys = row.keys()
    except AttributeError:
        return None
    if name not in keys:
        return None
    value = row[name]
    return None if value is None else str(value)


def _row_to_interrupt(row: Any) -> PendingInterrupt:
    return PendingInterrupt(
        approval_id=str(row["approval_id"]),
        thread_id=str(row["thread_id"]),
        checkpoint_version=int(row["checkpoint_version"]),
        node_id=str(row["node_id"]),
        request=str(row["request"]),
        payload=_load_json(str(row["payload"]), "payload"),
        status=InterruptStatus(str(row["status"])),
        deadline=(str(row["deadline"]) if row["deadline"] is not None else None),
        assigned_to=(str(row["assigned_to"]) if row["assigned_to"] is not None else None),
        resolved_at=(str(row["resolved_at"]) if row["resolved_at"] is not None else None),
        resolved_by=(str(row["resolved_by"]) if row["resolved_by"] is not None else None),
        reason=str(row["reason"] or ""),
        # 老库可能没有这一列：读不到就当「未消费」，不让升级把已有审批全废掉
        resumed_at=(_column(row, "resumed_at") if _column(row, "resumed_at") is not None else None),
    )


# ---------------------------------------------------------------- 恢复编排
def prune_with_interrupts(
    checkpoints: PrunableCheckpointStore,
    interrupts: InterruptStore,
    *,
    keep_per_thread: int = 10,
) -> int:
    """清理旧检查点，但跳过还有待审批中断的版本。

    为什么必须跳过：恢复审批时按 ``checkpoint_version`` 把检查点读回来。那个
    版本一旦被清掉，用户点「同意」只会拿到「查不到检查点」——而这条审批本来
    完全正常，坏的只是清理策略。这个组合函数存在的唯一理由就是把这条保护默认
    接上，不让每个调用方各自记得传 ``protected``。
    """
    pending = interrupts.pending()
    frozen = {(record.thread_id, record.checkpoint_version) for record in pending}
    return checkpoints.prune(
        keep_per_thread,
        protected=lambda thread_id, version: (thread_id, version) in frozen,
    )


@dataclass(frozen=True)
class ResumePlan:
    """一次恢复所需要的一切：检查点 + 触发它的那条审批。"""

    checkpoint: Checkpoint
    interrupt: PendingInterrupt

    @property
    def thread_id(self) -> str:
        return self.checkpoint.thread_id

    @property
    def payload(self) -> dict:
        """审批侧的载荷（审批人填的补充信息）。"""
        return dict(self.interrupt.payload)


def plan_resume(
    checkpoints: CheckpointStore,
    interrupts: InterruptStore,
    approval_id: str,
    *,
    allowed: tuple[InterruptStatus, ...] = (InterruptStatus.APPROVED,),
) -> ResumePlan:
    """校验并组装恢复所需的材料。

    三条校验，每条都对应一种真实的失败：

    1. 审批状态必须在 ``allowed`` 里。默认只认 ``approved``——``pending`` 还没批、
       ``rejected`` 明确否决。驳回后要重跑节点（``on_reject=retry``）时，调用方
       显式把 ``REJECTED`` 也加进来；不放进默认值，是为了让「驳回也能继续执行」
       这个决定在调用处可见，而不是悄悄生效
    2. 审批指向的检查点必须存在——可能被清理策略删了
    3. **该检查点必须仍是最新版本**（fencing）——否则状态已被推进，用旧审批恢复
       会得到错误状态
    """
    record = interrupts.get(approval_id)
    if record.status not in allowed:
        raise CannotResumeError(approval_id, record.status)
    # 第四道：同一条审批只能执行一次。
    # fencing 只看「检查点是不是最新」，挡不住「同一个最新检查点被执行两遍」——
    # 那种情况下版本号完全合法，副作用却会发生两遍。
    if record.is_consumed:
        raise AlreadyResumedError(approval_id, record.resumed_at or "")

    checkpoint = checkpoints.load(record.thread_id, record.checkpoint_version)
    latest = checkpoints.latest(record.thread_id)
    if latest.version != checkpoint.version:
        raise StaleInterruptError(approval_id, checkpoint.version, latest.version, record.thread_id)
    return ResumePlan(checkpoint=checkpoint, interrupt=record)
