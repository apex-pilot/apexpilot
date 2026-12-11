"""检查点与审批持久化。

两套存储、一个恢复入口（同步 / 异步各一套实现）：

- :class:`CheckpointStore` —— 图跑到哪（长期保留，可按版本回放）
- :class:`InterruptStore` —— 谁在等谁批（生命周期短，可跨线程列待办）
- :func:`plan_resume` —— 校验审批状态 + 检查点存在性 + **fencing 版本一致**，
  通过才给出恢复材料

同步宿主（脚本、CLI、测试）用 ``MemoryCheckpointStore`` / ``SqlCheckpointStore``；
已经有异步连接池的宿主（服务端）用 ``async_stores`` 里的同名异步版本，避免在事件循环里
做同步 IO。用哪套由构造 ``Engine`` 还是 ``AsyncEngine`` 决定。

设计口径见 ``docs/实施/裁决-Q10-Q14.md``（Q-10：独立表 + fencing token）。
"""

from .async_stores import (
    AsyncCheckpointStore,
    AsyncInterruptStore,
    AsyncMemoryCheckpointStore,
    AsyncMemoryInterruptStore,
    AsyncPrunableCheckpointStore,
    AsyncSqlCheckpointStore,
    AsyncSqlInterruptStore,
)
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
from .json_file import JsonFileSnapshotStore
from .models import (
    Checkpoint,
    InterruptStatus,
    PendingInterrupt,
    new_approval_id,
    utc_now,
)
from .stores import (
    CheckpointStore,
    InterruptStore,
    MemoryCheckpointStore,
    MemoryInterruptStore,
    PrunableCheckpointStore,
    ResumePlan,
    SqlCheckpointStore,
    SqlInterruptStore,
    plan_resume,
    prune_with_interrupts,
)

__all__ = (
    # 模型
    "Checkpoint",
    "PendingInterrupt",
    "InterruptStatus",
    "new_approval_id",
    "utc_now",
    # 存储
    "CheckpointStore",
    "InterruptStore",
    "MemoryCheckpointStore",
    "MemoryInterruptStore",
    "PrunableCheckpointStore",
    "ResumePlan",
    "SqlCheckpointStore",
    "SqlInterruptStore",
    "JsonFileSnapshotStore",
    "plan_resume",
    "prune_with_interrupts",
    # 存储（异步）
    "AsyncCheckpointStore",
    "AsyncInterruptStore",
    "AsyncMemoryCheckpointStore",
    "AsyncMemoryInterruptStore",
    "AsyncPrunableCheckpointStore",
    "AsyncSqlCheckpointStore",
    "AsyncSqlInterruptStore",
    # 错误
    "CheckpointError",
    "UnknownApprovalError",
    "UnknownThreadError",
    "AlreadyResolvedError",
    "AlreadyResumedError",
    "StaleInterruptError",
    "MissingCheckpointError",
    "CannotResumeError",
)
