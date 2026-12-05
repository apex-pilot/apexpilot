"""定时任务管理模块。

内核（``kernel/scheduler``）负责「何时触发」，本模块负责「任务是什么、跑过什么、
重启后怎么回来」。

用法：

```python
from apexpilot.modules.schedule import JobSpec, MemoryScheduleStore, ScheduleService

service = ScheduleService(app.ctx.scheduler, MemoryScheduleStore())
service.register_handler("purge_old_logs", purge_old_logs)
service.add(JobSpec(job_id="cleanup", schedule="cron:0 3 * * *",
                    handler_ref="purge_old_logs"))
service.restore()          # 启动时把库里的任务装回来
```

**本模块不提供 LLM 工具**：定时任务的增删改给模型随手调风险太高，而查询类工具需要
`ScheduleService` 实例——`AppContext` 用 `__slots__` 且没有服务定位器，硬塞一个模块级
变量会破坏「无模块级可变状态」约束。等 gateway 有统一的服务注入方式再补。

规格见 ``docs/实施/P2-T20-schedule模块规格.md``。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .errors import DuplicateHandlerError, UnknownHandlerError
from .handlers import Handler, HandlerRegistry
from .manifest import ABI, MANIFEST
from .models import JobSpec, JobView, RestoreReport, format_schedule, parse_schedule
from .service import ScheduleService
from .stores import MemoryScheduleStore, ScheduleStore, SqlScheduleStore

if TYPE_CHECKING:  # pragma: no cover - 仅类型标注
    from apexpilot.kernel import App

__all__ = (
    "MANIFEST",
    "ABI",
    "register",
    # 管理面
    "ScheduleService",
    "JobSpec",
    "JobView",
    "RestoreReport",
    # 存储
    "ScheduleStore",
    "MemoryScheduleStore",
    "SqlScheduleStore",
    # 处理器
    "HandlerRegistry",
    "Handler",
    # 表达式序列化
    "format_schedule",
    "parse_schedule",
    # 错误
    "UnknownHandlerError",
    "DuplicateHandlerError",
)


def register(app: "App") -> None:
    """把本模块装进 app。

    只登记 manifest，**不创建 ``ScheduleService``**：服务需要存储与处理器注册表，
    两者都是宿主的决定（用哪个库、注册哪些处理器）。模块只声明自己提供什么，
    不替宿主选实现。
    """
    app.ctx.modules.register(MANIFEST)
