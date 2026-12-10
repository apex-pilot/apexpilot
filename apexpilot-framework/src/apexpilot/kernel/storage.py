"""存储 SPI（关系库 / 文件 / 对象存储）：**只定接口，零实现**。

分工：接口归使用方（内核），实现在 adapters。这样内核不依赖任何驱动，也不被驱动反向依赖。

三条刻意的约束：

- **import 期不建 engine、不连库**：本文件只有协议与异常，加 import 不产生任何 IO。
  旧系统在模块顶层 ``create_async_engine(...)``，导致“import 即连库”，这个坑不能再踩。
- **未配置时给出明确错误**：调用方拿到的是 :class:`StorageNotConfiguredError`，
  而不是 ``AttributeError: 'NoneType' object has no attribute 'execute'``。
  :func:`unavailable` 就是为此准备的“快速失败实现”。
- 事务边界由实现方定义（:meth:`RelationalStore.transaction` 由实现用
  ``contextlib.contextmanager`` 装饰），内核只按协议使用。
"""

from __future__ import annotations

from typing import (
    Any,
    AsyncContextManager,
    Iterator,
    Mapping,
    Protocol,
    Sequence,
    runtime_checkable,
)

from .errors import ApexPilotError

__all__ = (
    "RelationalStore",
    "AsyncRelationalStore",
    "FileStore",
    "ObjectStore",
    "StorageError",
    "StorageNotConfiguredError",
    "unavailable",
)

#: 未配置存储时的统一错误文案（含下一步动作，避免只报“失败”）。
_NOT_CONFIGURED = "未配置存储实现；请由宿主向 app 注入 SessionProvider 或具体的 Store 实现"


class StorageError(ApexPilotError):
    """存储层异常基类（驱动错误、连接失败、键不存在等统一由此派生）。"""


class StorageNotConfiguredError(StorageError):
    """存储未配置。由 :func:`unavailable` 的实现或适配层在缺配置时抛出。"""


@runtime_checkable
class RelationalStore(Protocol):
    """关系库访问接口。实现方需保证参数化查询（不接受拼接好的值）。"""

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        """执行写入语句，返回受影响行数。"""
        ...  # pragma: no cover - 协议声明

    def query(self, sql: str, params: Sequence[Any] = ()) -> Sequence[Mapping[str, Any]]:
        """执行查询，返回行映射序列。"""
        ...  # pragma: no cover - 协议声明

    def transaction(self) -> Iterator[None]:
        """事务上下文。

        实现方用 ``contextlib.contextmanager`` 装饰，用法 ``with store.transaction():``。
        """
        ...  # pragma: no cover - 协议声明


@runtime_checkable
class AsyncRelationalStore(Protocol):
    """异步关系库访问接口。

    与 :class:`RelationalStore` 方法一一对应，只是全部 ``await``。宿主已经有异步连接池
    （SQLAlchemy async engine、aiomysql、asyncpg）时用它，避免在事件循环里做同步 IO：
    单机单会话无感，多会话并发时一个慢查询会把整个循环卡住。

    事务边界由实现方定义（:meth:`transaction` 由实现用 ``asynccontextmanager`` 装饰），
    用法 ``async with store.transaction(): ``。
    """

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        """执行写入语句，返回受影响行数。"""
        ...  # pragma: no cover - 协议声明

    async def query(self, sql: str, params: Sequence[Any] = ()) -> Sequence[Mapping[str, Any]]:
        """执行查询，返回行映射序列。"""
        ...  # pragma: no cover - 协议声明

    def transaction(self) -> AsyncContextManager[None]:
        """异步事务上下文。"""
        ...  # pragma: no cover - 协议声明


@runtime_checkable
class FileStore(Protocol):
    """文件存储接口：按 key 读写二进制，并可签发临时下载地址。"""

    def put(self, key: str, data: bytes, content_type: str = "") -> None:
        """写入对象（同 key 覆盖）。"""
        ...  # pragma: no cover - 协议声明

    def get(self, key: str) -> bytes:
        """读取对象；不存在时抛 :class:`StorageError`。"""
        ...  # pragma: no cover - 协议声明

    def delete(self, key: str) -> None:
        """删除对象；不存在视为成功（幂等）。"""
        ...  # pragma: no cover - 协议声明

    def exists(self, key: str) -> bool:
        """对象是否存在。"""
        ...  # pragma: no cover - 协议声明

    def presign(self, key: str, expires: int = 3600) -> str:
        """签发带有效期的下载地址（秒）。"""
        ...  # pragma: no cover - 协议声明


@runtime_checkable
class ObjectStore(FileStore, Protocol):
    """对象存储接口：在文件存储之上增加按前缀列举。"""

    def list_prefix(self, prefix: str) -> Sequence[str]:
        """列出某前缀下的全部 key。"""
        ...  # pragma: no cover - 协议声明


class _UnavailableStore:
    """未配置存储时的占位实现：任何调用都抛 :class:`StorageNotConfiguredError`。

    存在的意义是把“配置缺失”变成一次可读的失败，而不是 ``AttributeError`` 或静默 None。
    不提供任何真实的读写能力，因此不需要连接、不需要参数校验。
    """

    __slots__ = ()

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        raise StorageNotConfiguredError(_NOT_CONFIGURED)

    def query(self, sql: str, params: Sequence[Any] = ()) -> Sequence[Mapping[str, Any]]:
        raise StorageNotConfiguredError(_NOT_CONFIGURED)

    def transaction(self) -> Iterator[None]:
        raise StorageNotConfiguredError(_NOT_CONFIGURED)

    def put(self, key: str, data: bytes, content_type: str = "") -> None:
        raise StorageNotConfiguredError(_NOT_CONFIGURED)

    def get(self, key: str) -> bytes:
        raise StorageNotConfiguredError(_NOT_CONFIGURED)

    def delete(self, key: str) -> None:
        raise StorageNotConfiguredError(_NOT_CONFIGURED)

    def exists(self, key: str) -> bool:
        raise StorageNotConfiguredError(_NOT_CONFIGURED)

    def presign(self, key: str, expires: int = 3600) -> str:
        raise StorageNotConfiguredError(_NOT_CONFIGURED)

    def list_prefix(self, prefix: str) -> Sequence[str]:
        raise StorageNotConfiguredError(_NOT_CONFIGURED)

    def __repr__(self) -> str:
        return "UnavailableStore(configured=False)"


def unavailable() -> ObjectStore:
    """返回一个“所有方法都抛 :class:`StorageNotConfiguredError`”的存储实现。

    用于宿主没注入存储时仍能完成对象图装配——失败推迟到真正访问数据那一刻，
    且错误信息明确指向“未配置”，而不是一个无意义的空指针。
    """
    return _UnavailableStore()
