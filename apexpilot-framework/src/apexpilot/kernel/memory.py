"""长期记忆接口（SPI）。

架构 §2 把 ``memory`` 列为 L0 的可替换实现之一：宿主可以用 Redis、Postgres、
向量库做记忆，SDK 只认这个形状。kernel 自带内存实现放在 ``adapters/memory``。

**与知识库的区别**（这也是为什么是两个模块而不是一个）：知识库存共享的、只增
不改的语料，谁问都一样；记忆存归属某个主体的、会变的、需要覆盖更新的状态。
搞混的后果很具体——用户改了口，系统还记着旧的。

**为什么同步**：内存实现是字典，SQL 实现是本地读写，都不走网络。语义召回要算
向量（async，走网络），那件事在 ``modules/memory`` 里编排，不放进这个协议。

**为什么没有 search**：见上。让只想用 key-value 存记忆的来源 SQL 去实现一个它
无法实现的网络调用，最后必然退化成 ``NotImplementedError``。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol, Tuple, runtime_checkable

__all__ = (
    "AsyncMemoryStore",
    "MemoryEntry",
    "MemoryError",
    "MemoryHit",
    "MemoryInvalidError",
    "MemoryScope",
    "MemoryStore",
    "SCOPE_TYPES",
    "StaleMemoryError",
)

SCOPE_TYPES: Tuple[str, ...] = ("app", "tenant", "user", "thread")
"""内置的常用分域类型。**不是白名单**，宿主可以自定义。

``tenant`` 与 ``user`` 并列而不是做成独立字段：两者是同一件事（按主体隔离）的
不同取值。抽象成 scope 之后，Q-12 的 ``isolated`` / ``shared`` 两种拓扑共用同
一套代码；若把 ``tenant_id`` 做成独立维度，``isolated`` 拓扑会永远传一个恒定的
假租户，那个字段迟早变成无意义的仪式。

**为什么改成开放取值**（2026-12-07，替换 ApexPilot server 时暴露）：分域粒度是
**业务概念**，框架无从枚举。宿主需要 ``project`` / ``binding`` / ``agent`` /
``user_agent`` / ``session`` 这类更细的层级，把它们硬塞进默认元组会让框架绑死
某个宿主的业务模型——这正是「SDK 不绑宿主」要避免的。所以校验从「属于白名单」
改为「符合命名格式」：拼错仍有保护（``prject`` 会被拒），新增分域无需改框架。
"""

#: scope.type 的命名格式：小写字母开头，允许小写字母 / 数字 / 下划线。
#: 只挡明显的拼写错误（大写、空格、连字符），不限定具体业务取值。
_SCOPE_TYPE_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")


class MemoryError(Exception):
    """记忆操作失败。``str(exc)`` 形如 ``memory: 说明``。"""

    code = "memory"

    def __init__(self, message: str) -> None:
        super().__init__(f"{self.code}: {message}")


class MemoryInvalidError(MemoryError):
    """入参不合法：scope 类型未知、key 为空、value 不可 JSON 序列化。

    序列化在这里就校验而不是等落库时才发现：越晚发现，越可能已经写了一半
    （正文写进去了、向量没写），留下难以排查的半截状态。
    """

    code = "memory_invalid"


class StaleMemoryError(MemoryError):
    """乐观锁冲突：``expected_version`` 与库内当前版本不符。

    存在的理由很具体——两个并发请求读到同一份旧记忆、各自改写、后写的覆盖先写
    的，而「用户刚说换工作了」和「用户刚说还在原公司」互相覆盖后，没有任何报错
    能告诉你哪个对。
    """

    code = "memory_stale"

    def __init__(self, expected: int, actual: int) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"版本冲突：期望 {expected}，库内为 {actual}。"
            "先 get 拿到最新版本再改，或省略 expected_version 做无条件覆盖"
        )


@dataclass(frozen=True, slots=True)
class MemoryScope:
    """记忆的归属主体。

    ``type`` 是分域类别，``id`` 是具体实体（app_id / tenant_id / user_id /
    thread_id）。四元组 ``(type, id)`` 与 ``kind``、``key`` 一起构成主键。
    """

    type: str
    id: str

    def __post_init__(self) -> None:
        if not isinstance(self.type, str) or not self.type:
            raise MemoryInvalidError(
                f"scope.type 不能为空（内置常用值：{', '.join(SCOPE_TYPES)}）"
            )
        if not _SCOPE_TYPE_PATTERN.match(self.type):
            raise MemoryInvalidError(
                f"scope.type 格式非法 {self.type!r}：需小写字母开头，"
                f"只含小写字母 / 数字 / 下划线（内置常用值：{', '.join(SCOPE_TYPES)}）"
            )
        if not self.id or not str(self.id).strip():
            raise MemoryInvalidError(f"scope.id 不能为空（type={self.type!r}）")


def _as_utc(value: datetime) -> datetime:
    """统一成 aware UTC。naive 一律按 UTC 解释。

    库里存的是 aware UTC，但宿主从配置/环境变量读出来的 ``expires_at`` 往往是
    naive。直接相减会抛 ``TypeError: can't subtract offset-naive and offset-aware``，
    而那条脏数据会让整次读取崩掉——这比「按 UTC 理解」危险得多。
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True)
class MemoryEntry:
    """一条记忆。

    ``value`` 是结构化真相，``text`` 只是喂给嵌入模型的字符串——两者分开是因为
    合成一个字段就得从对象里拼自然语言，那等于把模板写进框架。
    """

    scope: MemoryScope
    kind: str
    key: str
    value: Any
    text: str | None = None
    meta: Mapping[str, Any] = field(default_factory=dict)
    version: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    #: 过期时刻。``None`` = 永不过期（默认，与旧行为一致）。
    #: 到期后：``get`` 返回 ``None``、``items``/``recall`` 不返回它，
    #: 但**不会自动删除**——删除要显式调 ``MemoryService.purge_expired``，
    #: 因为「看不见」和「真的没了」是两件事，后者不该由一次读触发。
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        if not self.kind or not self.kind.strip():
            raise MemoryInvalidError("kind 不能为空：它是分类维度，空值会让检索失去过滤依据")
        if not self.key or not str(self.key).strip():
            raise MemoryInvalidError(f"key 不能为空（kind={self.kind!r}）")
        if self.version < 0:
            raise MemoryInvalidError(f"version 不能为负（key={self.key!r}）：{self.version}")
        if self.text is not None and not isinstance(self.text, str):
            raise MemoryInvalidError(
                f"text 必须是字符串或 None（key={self.key!r}）：{type(self.text).__name__}"
            )
        if self.expires_at is not None and not isinstance(self.expires_at, datetime):
            raise MemoryInvalidError(
                f"expires_at 必须是 datetime 或 None（key={self.key!r}）："
                f"{type(self.expires_at).__name__}"
            )
        try:
            json.dumps(self.value, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise MemoryInvalidError(
                f"value 必须可 JSON 序列化（kind={self.kind!r} key={self.key!r}）：{exc}"
            ) from exc

    def vector_id(self, namespace: str = "memory") -> str:
        """语义库里的条目 id。

        带上 scope 是为了让召回能按前缀预过滤——多租户场景下把隔壁租户的记忆
        捞出来，不是精度问题，是串数据。
        """
        return f"{namespace}:{self.scope.type}:{self.scope.id}:{self.kind}:{self.key}"

    def is_expired(self, now: datetime | None = None) -> bool:
        """是否已过期。``expires_at`` 为 ``None`` 时恒为 ``False``。

        容错 naive/aware 混用：库里的 ``created_at`` 一律是 aware UTC，而宿主从
        配置文件里读出来的 ``expires_at`` 很可能是 naive。把 naive 当 UTC 比较，
        比直接抛 ``TypeError`` 友好——后者会让一条脏数据把整次读取搞崩。
        """
        if self.expires_at is None:
            return False
        current = _as_utc(now or datetime.now(timezone.utc))
        return current >= _as_utc(self.expires_at)


@dataclass(frozen=True, slots=True)
class MemoryHit:
    """一条召回结果。``score`` 越大越相关；降级到子串匹配时为 1.0 / 0.0。"""

    entry: MemoryEntry
    score: float


@runtime_checkable
class MemoryStore(Protocol):
    """记忆的精确存取。四件事：写、取一条、列一批、删。

    没有 ``search``——语义召回需要 ``EmbeddingProvider``（async、走网络），
    那属于 ``MemoryService`` 的编排职责。store 保持哑，才能用最简单的实现
    （一个 dict、一张表）接住它。
    """

    def put(self, entry: MemoryEntry, *, expected_version: int | None = None) -> MemoryEntry:
        """写入或覆盖，返回落库后的条目（``version`` 已递增）。

        同一 ``(scope, kind, key)`` 重复写入是覆盖，不是报错——记忆的本质就是
        「同一件事有了新说法」。``expected_version`` 非 ``None`` 时做乐观锁校验，
        不符抛 :class:`StaleMemoryError`。
        """

    def get(self, scope: MemoryScope, kind: str, key: str) -> MemoryEntry | None:
        """取一条，不存在返回 ``None``（不抛错：查不到记忆是正常情况）。"""

    def list(
        self,
        scope: MemoryScope,
        *,
        kind: str | None = None,
        limit: int = 100,
        prefix: str | None = None,
    ) -> Tuple[MemoryEntry, ...]:
        """列出某个 scope 下的记忆。按 ``updated_at`` 降序（最近的在前）。"""

    def delete(self, scope: MemoryScope, kind: str, key: str) -> bool:
        """删除，返回是否真的删掉了（不存在的 key 返回 ``False``，不抛错）。"""


@runtime_checkable
class AsyncMemoryStore(Protocol):
    """异步版记忆存储：语义与 :class:`MemoryStore` **完全一致**，只是每个方法要 ``await``。

    **为什么需要两个协议而不是一个**：宿主的持久化几乎都是 async 的（MySQL /
    Postgres / Redis 客户端都以 async 为主）。如果只给同步协议，宿主只有两条路——
    在同步方法里 ``asyncio.run()``（运行中的事件循环会直接拒绝），或另起线程跑
    独立 loop（把并发模型搞乱，异常传播也变得难追溯）。两条都不该逼使用者走。

    **不需要显式声明继承**：:class:`~apexpilot.modules.memory.MemoryService` 用
    ``inspect.isawaitable`` 探测返回值，只要方法返回可等待对象就会被正确 await。
    保留这个 Protocol 是为了让类型检查器和 IDE 知道“存在这种实现形态”。

    ``put`` 的 ``expected_version`` 语义与同步版一致：不符抛
    :class:`StaleMemoryError`。
    """

    async def put(
        self, entry: MemoryEntry, *, expected_version: int | None = None
    ) -> MemoryEntry:
        """写入或覆盖，返回落库后的条目（``version`` 已递增）。"""

    async def get(self, scope: MemoryScope, kind: str, key: str) -> MemoryEntry | None:
        """取一条，不存在返回 ``None``。"""

    async def list(
        self,
        scope: MemoryScope,
        *,
        kind: str | None = None,
        limit: int = 100,
        prefix: str | None = None,
    ) -> Tuple[MemoryEntry, ...]:
        """列出某个 scope 下的记忆，按 ``updated_at`` 降序。"""

    async def delete(self, scope: MemoryScope, kind: str, key: str) -> bool:
        """删除，返回是否真的删掉了。"""
