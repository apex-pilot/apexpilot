"""A2A 服务端：三个 JSON-RPC 方法 + 状态推进。

这一层不知道传输怎么走（HTTP / stdio / 队列都行），只做「拿一条 JSON-RPC 进来、
拿一条响应出去」——与 MCP 同构，复用同一份 ``gateway/jsonrpc.py`` 信封。

**不做客户端**（规格 §2）：客户端是宿主的，它知道自己要连谁、怎么鉴权、怎么重试。
SDK 做客户端就要内置发现/凭证/重试策略，等于替宿主选型。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from typing import Any, Protocol, runtime_checkable

from ..jsonrpc import (
    ERROR_INVALID_REQUEST,
    ERROR_METHOD_NOT_FOUND,
    JsonRpcError,
    error_response,
    is_notification,
    is_request,
    parse_message,
    response,
)
from .errors import (
    A2AError,
    InvalidPartError,
    InvalidTransitionError,
    TaskNotCancelableError,
    TaskNotFoundError,
)
from .models import (
    A2ARole,
    AgentCard,
    Message,
    Task,
    TaskState,
    TaskStatus,
    advance,
    push_message,
)
from .store import MemoryTaskStore, TaskStore

__all__ = ("A2AServer", "TaskExecutor")

#: 本实现支持的方法。少一个 ``message/stream`` 是**刻意的**（见规格 §2）：
#: 流式任务要与事件网关的背压语义对齐，单独一批做才有意义。
METHODS: tuple[str, ...] = ("message/send", "tasks/get", "tasks/cancel")


@runtime_checkable
class TaskExecutor(Protocol):
    """宿主实现：怎么把一个任务跑完。

    约定：

    - 用 :func:`advance` 推进状态，不要自己构造 ``Task``——否则状态机校验会被绕过；
    - 允许直接返回 ``completed``（同步短任务），也允许返回 ``input-required``
      （此时 ``TaskStatus`` 会强制要求带一条 ``agent`` 消息）；
    - **不能改 ``id`` / ``context_id``**：它们是服务端生成的身份，改了整个
      ``tasks/get`` 的引用关系就断了。
    """

    async def execute(self, task: Task) -> Task: ...


def _new_id() -> str:
    return uuid.uuid4().hex


class A2AServer:
    """A2A 协议服务端。

    :param card: 能力声明（纯数据，可序列化进 ``/.well-known/agent-card.json``）
    :param executor: 宿主实现的任务执行器
    :param store: 任务存储；默认内存（重启即空）
    """

    __slots__ = ("_card", "_executor", "_id_factory", "_store")

    def __init__(
        self,
        card: AgentCard,
        executor: TaskExecutor,
        store: TaskStore | None = None,
        *,
        id_factory: Any = None,
    ) -> None:
        if not isinstance(card, AgentCard):
            raise TypeError("card 必须是 AgentCard")
        if not isinstance(executor, TaskExecutor):
            raise TypeError("executor 必须实现 TaskExecutor（async execute）")
        self._card = card
        self._executor = executor
        self._store = store if store is not None else MemoryTaskStore()
        self._id_factory = id_factory or _new_id

    @property
    def card(self) -> AgentCard:
        return self._card

    @property
    def store(self) -> TaskStore:
        return self._store

    # ------------------------------------------------------------------ 方法
    async def message_send(self, params: Mapping[str, Any]) -> Task:
        """发一条消息：新任务，或在 ``input-required`` 的任务上补充输入。

        **一定返回 Task**（判断点 6）：A2A 允许这里返回裸 Message 表示「即时答复」，
        但那样客户端就失去了 ``tasks/get`` 的抓手——一次拿不到结果只能重发。
        """
        raw = params.get("message")
        if not isinstance(raw, Mapping):
            raise InvalidPartError("message/send 需要 message 对象（含 role 与 parts）")
        message = Message.from_dict(raw)
        if message.role is not A2ARole.USER:
            raise InvalidPartError(
                f"message/send 只接受 user 角色的消息，当前 role={message.role.value}"
            )

        task_id = message.task_id or (str(params.get("id") or "") or None)
        if task_id:
            return await self._resume(task_id, message)

        context_id = message.context_id or _new_id()
        task = Task(
            id=self._id_factory(),
            context_id=context_id,
            status=TaskStatus(TaskState.SUBMITTED),
            history=(message,),
        )
        # submitted 是入口态，立刻进 working：让客户端能观察到「已在跑」
        task = advance(task, TaskState.WORKING)
        task = await self._run(task)
        self._store.put(task)
        return task

    async def _resume(self, task_id: str, message: Message) -> Task:
        task = self._store.get(task_id)
        if task is None:
            raise TaskNotFoundError(
                f"任务 {task_id} 不存在；要么 id 打错，要么存储是内存实现且服务重启了"
            )
        if task.is_terminal:
            raise InvalidTransitionError(
                f"任务 {task_id} 已在终态 {task.state.value}，不能再补消息"
                "（要接着聊请开新任务，或带同一个 contextId）"
            )
        if task.state is not TaskState.INPUT_REQUIRED:
            raise InvalidTransitionError(
                f"任务 {task_id} 当前是 {task.state.value}，只有 input-required 能补消息"
            )
        task = push_message(task, message)
        task = advance(task, TaskState.WORKING)
        task = await self._run(task)
        self._store.put(task)
        return task

    async def _run(self, task: Task) -> Task:
        result = await self._executor.execute(task)
        if not isinstance(result, Task):
            raise TypeError(f"executor.execute 必须返回 Task，当前返回 {type(result).__name__}")
        if result.id != task.id or result.context_id != task.context_id:
            raise ValueError(
                f"executor 不能改任务的 id/context_id（task={task.id} → {result.id}）"
                "：身份由服务端生成，改了 tasks/get 的引用就断了"
            )
        return result

    def tasks_get(self, params: Mapping[str, Any]) -> Task:
        task_id = str(params.get("id") or "")
        if not task_id:
            raise InvalidPartError("tasks/get 需要 id")
        task = self._store.get(task_id)
        if task is None:
            raise TaskNotFoundError(
                f"任务 {task_id} 不存在；要么 id 打错，要么存储是内存实现且服务重启了"
            )
        return task

    def tasks_cancel(self, params: Mapping[str, Any]) -> Task:
        """取消。**只对非终态有效**（判断点 8）。"""
        task = self.tasks_get(params)
        if task.is_terminal:
            raise TaskNotCancelableError(
                f"任务 {task.id} 已是终态 {task.state.value}，取消没有意义"
                "（对已完成的取消返回成功，会让客户端误以为结果不会再有）"
            )
        canceled = advance(task, TaskState.CANCELED)
        self._store.put(canceled)
        return canceled

    # -------------------------------------------------------------- 协议入口
    async def handle(self, method: str, params: Mapping[str, Any] | None = None) -> Any:
        """按方法名分发，返回可直接塞进 JSON-RPC ``result`` 的对象。

        业务错误（任务不在 / 终态 / 参数形状不对）统一转成 ``JsonRpcError``，
        错误码落在实现自定义区间 ``-32001..-32099``（判断点 7）。
        """
        arguments: Mapping[str, Any] = params if isinstance(params, Mapping) else {}
        try:
            if method == "message/send":
                return (await self.message_send(arguments)).to_dict()
            if method == "tasks/get":
                return self.tasks_get(arguments).to_dict()
            if method == "tasks/cancel":
                return self.tasks_cancel(arguments).to_dict()
        except A2AError as exc:
            raise JsonRpcError(exc.code, str(exc), exc.data) from exc
        raise JsonRpcError(
            ERROR_METHOD_NOT_FOUND,
            f"未知方法 {method!r}；支持 {' / '.join(METHODS)}",
        )

    async def handle_rpc(self, raw: str | bytes) -> str:
        """吃一条 JSON-RPC 文本，吐一条响应文本。

        返回空串表示「这条是通知，不该回包」——传输层据此不回 body。
        """
        message_id: Any = None
        try:
            envelope = parse_message(raw)
            message_id = envelope.get("id")
            if is_notification(envelope):
                return ""
            if not is_request(envelope):
                raise JsonRpcError(
                    ERROR_INVALID_REQUEST,
                    "A2A 服务端只接受请求（同时带 method 与 id）",
                )
            result = await self.handle(str(envelope["method"]), envelope.get("params"))
            payload = response(message_id, result)
        except JsonRpcError as exc:
            payload = error_response(message_id, exc.code, exc.message, exc.data)
        return json.dumps(payload, ensure_ascii=False)
