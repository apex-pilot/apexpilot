"""Kernel 日志：给 ``AppContext`` 提供带 ``app_id`` / ``trace_id`` 的 logger。

约束：

1. **不修改根 logger 配置**：不调用 ``logging.basicConfig``，不改根 logger 的 level /
   handlers / propagate。根 logger 归宿主。
2. **宿主优先**：若根 logger 已有 handler（宿主自己配过），则本模块不装自己的 handler，
   让记录沿 ``propagate`` 交给宿主输出；记录上仍会带 ``app_id`` / ``trace_id`` 字段，
   宿主 formatter 想用就能用。
3. **未配置时才自建**：只有在根 logger 没有任何 handler 时，才给该 app 的 logger 装**一个**
   带前缀的 StreamHandler，并关掉 ``propagate`` 避免重复输出。
4. **降级可用**：只用标准库 ``logging``，未安装任何可选依赖也能工作。
5. **模块顶层零副作用**：import 本文件不创建 logger / handler / formatter，不读环境变量。

``trace_id`` 的约定：本模块只负责“有就带上”，不负责生成。``kernel/trace`` 通过
``logging.LoggerAdapter`` 或 filter 把 ``trace_id`` 写进 ``LogRecord``，本模块的 filter
不会覆盖已有值（见 :data:`TRACE_ID_ATTR`）。
"""

from __future__ import annotations

import logging
import sys
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:  # 仅类型检查期引入，运行时无 kernel 内部环
    from .context import AppContext

__all__ = (
    "get_logger",
    "AppLogFilter",
    "AppLogFormatter",
    "APP_ID_ATTR",
    "TRACE_ID_ATTR",
    "LOGGER_NAMESPACE",
)

#: SDK 创建的 logger 所在命名空间（``apexpilot.<app_name>.<name>``）。
LOGGER_NAMESPACE = "apexpilot"

#: 日志记录上承载 app 标识 / 追踪标识的字段名。``kernel/trace`` 按这两个名字注入。
APP_ID_ATTR = "app_id"
TRACE_ID_ATTR = "trace_id"

#: 自建 handler 的标记属性，用于“幂等 + 只清理自己的 handler”。
_OWN_HANDLER_FLAG = "_apexpilot_own_handler"

_LOG_FORMAT = "%(asctime)s %(levelname)s [app=%(app_id)s trace=%(trace_id)s] %(name)s: %(message)s"
_PLACEHOLDER = "-"


class AppLogFilter(logging.Filter):
    """给记录补 ``app_id`` / ``trace_id`` 字段；不覆盖调用方已经设置的值。"""

    def __init__(self, app_id: str) -> None:
        super().__init__()
        self.app_id = app_id

    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(record, APP_ID_ATTR, None):
            setattr(record, APP_ID_ATTR, self.app_id)
        if not hasattr(record, TRACE_ID_ATTR):
            setattr(record, TRACE_ID_ATTR, None)
        return True


class AppLogFormatter(logging.Formatter):
    """容错 formatter：字段缺失时退化为 ``-``，避免因第三方 handler 直接格式化而炸掉。"""

    def format(self, record: logging.LogRecord) -> str:
        if getattr(record, APP_ID_ATTR, None) is None:
            setattr(record, APP_ID_ATTR, _PLACEHOLDER)
        if getattr(record, TRACE_ID_ATTR, None) is None:
            setattr(record, TRACE_ID_ATTR, _PLACEHOLDER)
        return super().format(record)


def _level_of(log_level: str) -> int:
    """把配置里的级别名转成 int；非法值退化 INFO（配置校验已在 Settings.validate 做过）。"""
    resolved = logging.getLevelName(str(log_level).strip().upper())
    return resolved if isinstance(resolved, int) else logging.INFO


def _own_handlers(logger: logging.Logger) -> list[logging.Handler]:
    return [h for h in logger.handlers if getattr(h, _OWN_HANDLER_FLAG, False)]


def _build_own_handler() -> logging.Handler:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(AppLogFormatter(_LOG_FORMAT))
    setattr(handler, _OWN_HANDLER_FLAG, True)
    return handler


def get_logger(ctx: "AppContext", name: Optional[str] = None) -> logging.Logger:
    """取（并幂等装配）属于该 app 的 logger。

    :param ctx: 实例上下文；logger 名字与 ``app_id`` 都来自它
    :param name: 可选的子 logger 名，最终形如 ``apexpilot.<app_name>.<name>``
    :return: 标准库 ``logging.Logger``（不是 LoggerAdapter，调用方无需改类型用法）

    说明：同一进程内多个 app 若 ``app_name`` 相同，会拿到同一个 ``Logger`` 对象——这是
    有意为之，logger 属于“进程级资源”，不随 app 隔离；隔离靠记录上的 ``app_id`` 字段。
    多实例差异体现在各自的 ``app_id`` 与 ``AppContext.logger`` 引用上。
    """
    app_name = getattr(ctx.settings, "app_name", "") or "app"
    logger_name = f"{LOGGER_NAMESPACE}.{app_name}"
    if name:
        logger_name = f"{logger_name}.{name}"

    logger = logging.getLogger(logger_name)
    logger.setLevel(_level_of(ctx.settings.log_level))

    # filter 幂等：同一 logger 上按 app_id 去重（同 app_name 的多个 app 各自一份 filter）
    if not any(isinstance(f, AppLogFilter) and f.app_id == ctx.app_id for f in logger.filters):
        logger.addFilter(AppLogFilter(ctx.app_id))

    root = logging.getLogger()
    if root.handlers:
        # 宿主已配置输出：沿用，不自建 handler、不重复输出
        logger.propagate = True
        for handler in _own_handlers(logger):
            logger.removeHandler(handler)
    else:
        logger.propagate = False
        if not _own_handlers(logger):
            logger.addHandler(_build_own_handler())

    return logger
