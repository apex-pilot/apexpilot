"""事件总线：进程内发布 / 订阅，外加可选的持久化、重放与死信。

**隔离前提（不得推翻）**：处理器列表挂在 **实例** 上，模块级没有 registry。
两个 ``EventBus`` 之间互不可见，因此一进程多 app 天然隔离；这条从最初的上下文实现
迁到本文件时原样保留。

几条刻意的行为约定：

- :meth:`EventBus.publish` **不抛异常**：单个 handler 失败只进死信，不中断同事件的
  其他 handler，也不把发布方（通常是业务主流程）拖垮。消费方的 bug 不该让发布失败。
- 存储（``EventStore``）的读写失败同样进死信而不上抛，理由同上；存储故障由监控侧
  读死信发现，而不是让一次投递变成一次业务异常。
- 没有 store 时只投递不持久化，:meth:`EventBus.replay` 返回空元组——这是
  “内核可无 DB 启动”的前提。
- 支持 ``subscribe("*", h)`` 通配订阅，便于审计 / 调试侧统一观察全部事件。
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence, runtime_checkable

__all__ = (
    "Event",
    "EventBus",
    "EventKind",
    "EventStore",
    "DeadLetter",
    "RedeliveryReport",
)

#: 通配订阅的主题名（只用于 ``subscribe``，不会作为真实事件主题出现）。
WILDCARD = "*"

#: 存储侧失败在死信里的“处理器名”，与业务 handler 区分开。
_STORE_HANDLER_NAME = "<store>"

Handler = Callable[["Event"], None]


def _require_text(value: object, field_name: str) -> str:
    """非空字符串校验；返回去空白后的值。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} 必须是非空字符串，当前为 {value!r}")
    return value.strip()


class EventKind(StrEnum):
    """事件的投递类别。**只有两类**，因为投递策略只有两种。

    不按「命令类 / 控制类」再细分：多出来的枚举值没有对应的行为分支，就是
    「声明了但没人读」的翻版（见 ``docs/实施/P3-事件网关增强规格.md`` 判断点 2）。

    ``None`` 不等于某个默认值——它表示「发布方没声明」，此时投递策略退回按主题
    前缀判定（:func:`gateway.event.models.default_policy_of`）。这条兜底是必须的：
    已有代码不写 ``kind`` 也能照旧跑。
    """

    #: 观测数据：丢了无所谓，队列满时丢最旧。
    TELEMETRY = "telemetry"
    #: 领域事件：丢不起，队列满时断开订阅者，让它带 ``Last-Event-ID`` 回来补课。
    DOMAIN = "domain"


@dataclass(frozen=True)
class Event:
    """一条事件。

    ``payload`` 在构造时冻结成只读视图：同一个事件会依次交给多个 handler，
    若 payload 可变，先跑的 handler 就能改掉后跑 handler 看到的内容，
    这种串改几乎不可能在线上复现。
    """

    type: str
    payload: Mapping[str, Any]
    #: 投递类别。``None`` = 没声明，退回按主题前缀判定。**显式声明优先**，两套规则
    #: 不投票——否则丢弃发生时没人能说清是哪条规则决定的。
    kind: Optional[EventKind] = None
    version: int = 1
    event_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    timestamp: float = field(default_factory=time.time)
    app_id: str = ""
    #: 在 ``EventStore`` 里的 offset（从 1 起）。
    #:
    #: 只有配了 store 时才非 0：对外订阅（事件网关）靠它做 ``Last-Event-ID`` 续推。
    #: 没配 store 时恒为 0，**不要**拿它当「第几条事件」用——那是另一套语义。
    offset: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "type", _require_text(self.type, "type"))
        if not isinstance(self.payload, Mapping):
            raise TypeError(f"payload 必须是 Mapping，当前为 {type(self.payload).__name__}")
        object.__setattr__(self, "payload", MappingProxyType(dict(self.payload)))
        if self.kind is not None and not isinstance(self.kind, EventKind):
            raise TypeError(
                f"kind 必须是 EventKind 或 None，当前为 {type(self.kind).__name__}；"
                f"传字符串不会自动转换（允许：{[k.value for k in EventKind]}）"
            )
        if self.version < 1:
            raise ValueError(f"version 必须 >= 1，当前为 {self.version!r}")
        if self.offset < 0:
            raise ValueError(f"offset 不能为负，当前为 {self.offset!r}")


@runtime_checkable
class EventStore(Protocol):
    """事件存储接口。实现在 adapters（库表 / 消息队列 / 文件）。

    只声明两个动作：追加得到 offset、按 offset 增量读。内核不认识任何具体存储。
    """

    def append(self, event: Event) -> int:
        """追加一条事件，返回它在存储里的 offset。"""
        ...  # pragma: no cover - 协议声明

    def read_since(self, offset: int, limit: int) -> Sequence[Event]:
        """从 ``offset`` 之后读取至多 ``limit`` 条事件。"""
        ...  # pragma: no cover - 协议声明


@dataclass(frozen=True)
class DeadLetter:
    """handler 失败的一条记录：哪条事件、哪个 handler、什么错。

    死信是“事件不丢”的最低保障：这里只做进程内留存与读取，落盘由 adapters 决定。
    """

    event: Event
    handler_name: str
    error: str
    #: 已被重投几次（成功一次即出列，所以只统计失败次数）
    attempts: int = 0
    #: 达到重投上限，或目标 handler 已不存在。**不再被 redeliver 选中**
    exhausted: bool = False


@dataclass(frozen=True)
class RedeliveryReport:
    """一次显式重投的结果。"""

    attempted: int = 0
    succeeded: int = 0
    failed: int = 0
    #: handler 已不存在，无法重投（已被 unsubscribe 或名字变了）
    skipped: int = 0
    #: 本次因达到 ``max_attempts`` 而被标记 exhausted 的条数
    exhausted: int = 0
    #: 重投之后仍留在死信列表里的条数
    remaining: int = 0


def _handler_name(handler: Any) -> str:
    """取 handler 的可读名，用于死信定位（lambda / 偏函数也能给个可辨认的名字）。"""
    for attr in ("__name__", "__qualname__"):
        name = getattr(handler, attr, None)
        if isinstance(name, str) and name:
            return name
    return repr(handler)


class EventBus:
    """进程内事件总线，**归属单个 app**。

    状态全在实例上（处理器表、store 引用、死信列表），没有模块级单例。
    """

    __slots__ = ("_app_id", "_handlers", "_store", "_dead_letters", "_lock")

    def __init__(
        self,
        app_id: str,
        store: Optional[EventStore] = None,
        dead_letters: Optional[list[DeadLetter]] = None,
    ) -> None:
        """构造总线。

        :param app_id: 事件上打的实例标识（便于跨实例排查）
        :param store: 可选的事件存储；``None`` 表示不持久化
        :param dead_letters: 可选的死信列表。传入时**按引用使用**，便于宿主集中收集；
            这是宿主显式选择共享的对象，内核不做防御性复制
        """
        self._app_id = app_id
        self._handlers: dict[str, list[Handler]] = {}
        self._store = store
        self._dead_letters: list[DeadLetter] = dead_letters if dead_letters is not None else []
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ 属性与视图
    @property
    def app_id(self) -> str:
        """本总线归属的 app 标识。"""
        return self._app_id

    def topics(self) -> tuple[str, ...]:
        """当前有订阅者的主题（只读快照）。"""
        with self._lock:
            return tuple(self._handlers)

    def handlers_of(self, event_type: str) -> tuple[Handler, ...]:
        """某主题当前的处理器快照（只读，不含通配订阅者）。"""
        name = _require_text(event_type, "event_type")
        with self._lock:
            return tuple(self._handlers.get(name, ()))

    def __len__(self) -> int:
        """有订阅者的主题数量（诊断用，不是处理器总数）。"""
        with self._lock:
            return len(self._handlers)

    def __repr__(self) -> str:
        return f"EventBus(app_id={self._app_id!r}, topics={self.topics()!r})"

    # ---------------------------------------------------------------- 订阅管理
    def subscribe(self, event_type: str, handler: Handler) -> None:
        """订阅主题；``event_type`` 传 ``"*"`` 表示收全部事件。

        :raises TypeError: handler 不可调用
        """
        name = _require_text(event_type, "event_type")
        if not callable(handler):
            raise TypeError("handler 必须可调用")
        with self._lock:
            self._handlers.setdefault(name, []).append(handler)

    def unsubscribe(self, event_type: str, handler: Handler) -> None:
        """取消订阅；对未订阅过的处理器是空操作（幂等，不报错）。"""
        name = _require_text(event_type, "event_type")
        with self._lock:
            handlers = self._handlers.get(name)
            if not handlers:
                return
            try:
                handlers.remove(handler)
            except ValueError:
                return
            if not handlers:
                self._handlers.pop(name, None)

    # ------------------------------------------------------------------ 发布与重放
    def publish(
        self,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        kind: Optional[EventKind] = None,
    ) -> Event:
        """发布事件：有 store 时先落库再投递，返回构造好的事件本体。

        永不向上抛业务异常：单个 handler 失败、存储读写失败都只记死信。

        :param kind: 显式声明投递类别。``None``（默认）表示不声明，投递策略退回
            按主题前缀判定——**已有调用一行都不用改**。
        """
        event = Event(type=event_type, payload=payload, kind=kind, app_id=self._app_id)
        offset = self._append(event)
        if offset is not None:
            # 必须在投递前把 offset 填进去：handler 看到的事件要与流里发出去的一致
            event = replace(event, offset=offset)
        for handler in self._targets(event.type):
            try:
                handler(event)
            except Exception as exc:  # noqa: BLE001 - 处理器异常一律隔离，转死信
                self._record_dead_letter(event, _handler_name(handler), exc)
        return event

    def has_store(self) -> bool:
        """是否配了持久化。事件网关据此决定「能不能补课」（不配就只推新事件）。"""
        return self._store is not None

    def read_with_offsets(
        self, since_offset: int = 0, limit: int = 100
    ) -> tuple[Event, ...]:
        """按 offset 增量读，返回的事件带 ``offset`` 字段。

        **对存储的最小契约**：``EventStore.read_since(offset, limit)`` 返回的顺序就是
        offset 递增顺序，且第一条的 offset 是 ``offset + 1``。这与 ``append()`` 返回
        递增 offset 一致，SQL 自增主键与 MQ partition offset 都满足。

        没配 store 时返回空元组（不是报错）——调用方据此判断「补课不可用」。
        """
        if self._store is None:
            return ()
        events = self._store.read_since(since_offset, limit)
        # store 自己填了 offset 就用它的（环形/有保留上限的实现会丢老条目，
        # 那时按序号推断出来的 offset 是错的）；没填才退回按位置数
        return tuple(
            event if event.offset else replace(event, offset=since_offset + 1 + index)
            for index, event in enumerate(events)
        )

    def replay(self, since_offset: int = 0, limit: int = 100) -> tuple[Event, ...]:
        """从 store 重放事件；没有 store 时返回空元组（不是报错）。"""
        return self.read_with_offsets(since_offset, limit)

    def dead_letters(self) -> tuple[DeadLetter, ...]:
        """死信快照（按发生顺序）。"""
        with self._lock:
            return tuple(self._dead_letters)

    def redeliver(self, *, limit: int = 100, max_attempts: int = 3) -> RedeliveryReport:
        """把死信重投给**它原来的 handler**。

        **显式调用，不做自动重试**：多久重试一次、高峰期要不要暂停，只有宿主的流量
        与 SLO 知道。SDK 起个后台线程自动重试，等于把「一个坏 handler 拖垮整个进程」
        写成默认行为（见 ``docs/实施/P3-事件网关增强规格.md`` 判断点 3）。

        两条上限（判断点 4）：``limit`` 管本次处理多少条，``max_attempts`` 管单条累计
        几次。成功一次即出列——留着会让下次再跑一遍，而它已经成功过了。

        与 :meth:`publish` 同口径：重投失败也不上抛，只更新死信里的尝试次数与错误。
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError(f"limit 必须是正整数，当前 {limit!r}")
        if not isinstance(max_attempts, int) or isinstance(max_attempts, bool) or max_attempts < 1:
            raise ValueError(f"max_attempts 必须是正整数，当前 {max_attempts!r}")

        with self._lock:
            # 快照：重投期间 publish 仍会往 _dead_letters 里加新条目，别边遍历边改
            eligible = [
                entry
                for entry in self._dead_letters
                if not entry.exhausted and entry.attempts < max_attempts
            ][:limit]

        succeeded = failed = skipped = exhausted = 0
        for entry in eligible:
            handler = self._lookup_handler(entry.event.type, entry.handler_name)
            if handler is None:
                # handler 已注销：标 exhausted，别让它永远赖在列表里被反复选中
                self._mark_dead_letter(entry, exhausted=True)
                skipped += 1
                continue
            try:
                handler(entry.event)
            except Exception as exc:  # noqa: BLE001 - 与 publish 同口径，失败不外抛
                attempts = entry.attempts + 1
                reached = attempts >= max_attempts
                self._mark_dead_letter(
                    entry,
                    attempts=attempts,
                    error=str(exc) or type(exc).__name__,
                    exhausted=reached,
                )
                failed += 1
                exhausted += 1 if reached else 0
            else:
                self._drop_dead_letter(entry)
                succeeded += 1

        return RedeliveryReport(
            attempted=len(eligible),
            succeeded=succeeded,
            failed=failed,
            skipped=skipped,
            exhausted=exhausted,
            remaining=len(self.dead_letters()),
        )

    def clear(self) -> None:
        """释放本实例持有的全部事件侧状态：订阅与死信。"""
        with self._lock:
            self._handlers.clear()
            self._dead_letters.clear()

    # -------------------------------------------------------------------- 内部
    def _targets(self, event_type: str) -> tuple[Handler, ...]:
        """取本次投递的处理器快照：先精确订阅者，再通配订阅者。

        取快照时只短暂持锁，不持锁执行 handler——handler 内部再订阅 / 取消订阅不会死锁。
        """
        with self._lock:
            wildcard = tuple(self._handlers.get(WILDCARD, ()))
            if event_type == WILDCARD:
                # 字面主题就是通配名时，避免同一处理器被投递两次
                return wildcard
            exact = tuple(self._handlers.get(event_type, ()))
        return exact + wildcard

    def _append(self, event: Event) -> int | None:
        """把事件写进 store（若配置了），返回 offset。

        写失败转死信并返回 ``None``，不影响后续投递。
        """
        if self._store is None:
            return None
        try:
            return self._store.append(event)
        except Exception as exc:  # noqa: BLE001 - 存储故障不拖垮发布方
            self._record_dead_letter(event, _STORE_HANDLER_NAME, exc)
            return None

    def _lookup_handler(self, event_type: str, name: str) -> Optional[Handler]:
        """按名字找回原 handler。找不到返回 ``None``（多半是已被 unsubscribe）。

        靠名字而不是持有引用：死信要能序列化 / 跨重启留存，存 handler 对象就做不到。
        代价是同名 handler 会被认成同一个——所以 :func:`_handler_name` 优先取
        ``__qualname__``，它在同一模块内是唯一的。
        """
        for handler in self._targets(event_type):
            if _handler_name(handler) == name:
                return handler
        return None

    def _mark_dead_letter(self, target: DeadLetter, **changes: Any) -> None:
        """按**对象身份**就地更新一条死信（frozen dataclass 只能 replace）。

        用 ``is`` 而不是值比较：同一个 handler 对同一条事件可能留下多条死信，
        值比较会改错那一条。
        """
        with self._lock:
            for index, entry in enumerate(self._dead_letters):
                if entry is target:
                    self._dead_letters[index] = replace(entry, **changes)
                    return

    def _drop_dead_letter(self, target: DeadLetter) -> None:
        """重投成功后出列。"""
        with self._lock:
            self._dead_letters[:] = [e for e in self._dead_letters if e is not target]

    def _record_dead_letter(self, event: Event, handler_name: str, exc: BaseException) -> None:
        entry = DeadLetter(
            event=event,
            handler_name=handler_name,
            error=f"{type(exc).__name__}: {exc}",
        )
        with self._lock:
            self._dead_letters.append(entry)
