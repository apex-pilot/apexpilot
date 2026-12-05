"""内核异常层次。

设计约束：

- 零第三方依赖（只有标准库）；异常基类只有一个，使用方可 ``except ApexPilotError`` 统一兜。
- 无模块级状态：本文件只定义类型。
- 不把异常做成“默认值的替代品”：内核缺配置 / 缺依赖时一律显式报错（fail-fast），
  不接受静默降级。

为什么单独一个文件而不是塞进 settings.py：
``settings`` / ``context`` / ``app`` 都要抛异常，而 ``settings`` 不得 import ``context``
（否则成环）。错误类型下沉到本模块，使 kernel 内部依赖保持单向；``module`` / ``graph``
的校验异常也定义在这里，让“所有内核异常都能被同一个基类兜住”。
"""

from __future__ import annotations

__all__ = (
    "ApexPilotError",
    "SettingsError",
    "ToolNotFoundError",
    "DuplicateToolError",
    "AbiIncompatibleError",
    "AppStateError",
    "MissingDependencyError",
    "CircularDependencyError",
    "DuplicateModuleError",
    "UnknownModuleError",
    "GraphValidationError",
    "UnreachableNodeError",
    "GraphSchemaTooNewError",
    "DuplicateNodeError",
    "ScheduleError",
    "CronError",
    "DuplicateJobError",
)


class ApexPilotError(Exception):
    """SDK 所有异常的基类（使用方可据此做粗粒度捕获）。"""


class SettingsError(ApexPilotError, ValueError):
    """配置非法。由 ``Settings.validate()`` / ``Settings.from_env()`` 抛出。

    同时继承 ``ValueError``，便于习惯 ``except ValueError`` 的宿主代码捕获。
    """


class ToolNotFoundError(ApexPilotError, LookupError):
    """工具未注册。"""


class DuplicateToolError(ApexPilotError, ValueError):
    """同一个 app 内工具重名。

    按 策略取“拒绝”：同一 app 内重复注册同名工具直接报错，
    不做静默覆写（静默覆写会让“谁最终生效”变得不可推断）。
    不同 app 之间注册同名工具互不影响，不抛本异常。
    """


class AbiIncompatibleError(ApexPilotError, ValueError):
    """模块声明的 ABI 与宿主不兼容，整个模块被拒载。

    拒载是原子的：出错的模块不留下任何登记残留（工具、事件、路由一个都不上），
    其余模块照常启动。错误信息固定带四段（插件要求 / 宿主支持 / 原因 / 修复），
    使人不读宿主源码就能选对动作。
    """


class AppStateError(ApexPilotError, RuntimeError):
    """App 生命周期状态非法（例如 shutdown 之后再次 startup）。"""


# ------------------------------------------------------------------ 模块清单相关
class MissingDependencyError(ApexPilotError, LookupError):
    """启用的模块依赖了未注册的模块。

    错误信息按“谁需要 → 缺哪个”成对给出，便于直接定位是哪份 manifest 写错了依赖。
    只有**被启用**的模块会参与校验：关闭的可选模块不必把依赖也装上。
    """


class CircularDependencyError(ApexPilotError, ValueError):
    """模块依赖成环。错误信息给出环的完整路径（``a → b → c → a``），而不是只说“有环”。"""


class DuplicateModuleError(ApexPilotError, ValueError):
    """同一个注册表里重复注册了相同 id 的模块。"""


class UnknownModuleError(ApexPilotError, LookupError):
    """查询 / 启用了未注册的模块 id。

    与 ``MissingDependencyError`` 的区别：这里是被查的模块本身不存在，
    而不是某个模块的依赖缺失。
    """


# -------------------------------------------------------------------- 图结构相关
class GraphValidationError(ApexPilotError, ValueError):
    """图结构不合法（入口缺失、边端点不存在、自环等）。信息里指明具体节点或边。"""


class UnreachableNodeError(GraphValidationError):
    """存在从入口不可达的节点。信息里列出全部不可达节点 id。"""


class GraphSchemaTooNewError(GraphValidationError):
    """图的 schema 版本高于本内核支持的版本。信息里给出双方版本号。"""


class DuplicateNodeError(GraphValidationError):
    """图里出现重复的节点 id。"""


# -------------------------------------------------------------------- 定时任务相关
class ScheduleError(ApexPilotError, ValueError):
    """调度配置不合法（表达式非法、任务 id 重复等）。"""


class CronError(ScheduleError):
    """cron 表达式无法解析。

    单独定义是为了让「用户在配置里写错了」与「调度器内部出错」可区分——
    前者该直接回给调用方，后者该报警。
    """


class DuplicateJobError(ScheduleError):
    """同一个调度器里加入了重复的 ``job_id``。"""
