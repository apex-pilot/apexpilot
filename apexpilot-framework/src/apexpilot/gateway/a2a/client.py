"""A2A 客户端侧（Q-27）：把别的 Agent 当成一个可调用的任务服务。

与服务端（:mod:`apexpilot.gateway.a2a.server`）正好相反：那边我们**被**调用，这边我们
**去**调用。两者共用同一份模型与错误码，因为协议是同一个。

三个刻意的取舍：

1. **传输是一个协议，不是一段 HTTP 代码**。``A2ATransport.call(envelope) -> response``
   这一层，同进程、HTTP、消息队列都能实现。SDK 自带 :class:`InProcessTransport`——
   它让"两个 app 在同一个进程里对接"成为一行代码，测试与本地多 Agent 编排都要它。
2. **六态必须被显式消费**。``input-required`` 不是错误，是协议的一部分：任务停在那里
   等补充信息。把它当失败处理，客户端就会在"需要确认一下"这种正常场景上崩掉。
3. **不做任务推送**。A2A 的 ``tasks/pushNotificationConfig`` 需要回调地址、可达性与
   重试策略——那是宿主的部署问题，SDK 硬编一套只会和宿主的网关打架。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any, AsyncIterator, Awaitable, Callable, Mapping, Optional, Protocol

from ...kernel.errors import ApexPilotError
from .models import A2ARole, Message, Task, TaskState, TextPart
from .server import A2AServer

__all__ = (
    "A2AClient",
    "A2AClientError",
    "A2AMethodUnsupportedError",
    "A2ARemoteError",
    "A2ATransport",
    "A2ATransportError",
    "InProcessTransport",
)


class A2AClientError(ApexPilotError):
    """客户端侧错误的基类。"""

    code = "a2a_client"

    def __init__(self, message: str) -> None:
        super().__init__(f"{self.code}: {message}")


class A2ATransportError(A2AClientError):
    """传输层失败（连不上、超时、返回了非 JSON）。

    与 :class:`A2ARemoteError` 分开：前者该重试或换端点，后者是对方明确拒绝了这次调用，
    重试也不会好。
    """

    code = "a2a_transport"


class A2ARemoteError(A2AClientError):
    """对方回了 JSON-RPC error。``rpc_code`` 保留原始码（-32001 起是业务错误区间）。"""

    code = "a2a_remote"

    def __init__(self, rpc_code: int, message: str, *, data: object = None) -> None:
        self.rpc_code = rpc_code
        self.data = data
        super().__init__(f"[{rpc_code}] {message}")


class A2AMethodUnsupportedError(A2AClientError):
    """服务端/传输不支持这个方法。

    单独一个类型，是因为调用方该做的动作不同：换方法，而不是重试。
    """

    code = "a2a_method_unsupported"


class A2ATransport(Protocol):
    """传输：吃一条 JSON-RPC 请求，吐一条 JSON-RPC 响应。

    实现方要保证「同一条请求的响应与请求 id 对得上」——A2A 不像 MCP 那样有长连接与
    并发在飞，一次一往返即可。
    """

    async def call(self, envelope: Mapping[str, Any]) -> Mapping[str, Any]: ...


class InProcessTransport:
    """同进程直连一个 :class:`A2AServer`。

    存在的理由不是省一次网络调用，而是让「多 Agent 编排」在单进程里可测：A 的客户端
    直接对着 B 的 server，错误码、状态机、input-required 都是真的，只是没走网络。
    """

    __slots__ = ("_server",)

    def __init__(self, server: A2AServer) -> None:
        if not isinstance(server, A2AServer):
            raise TypeError(f"server 必须是 A2AServer，当前为 {type(server).__name__}")
        self._server = server

    @property
    def server(self) -> A2AServer:
        return self._server

    async def call(self, envelope: Mapping[str, Any]) -> Mapping[str, Any]:
        raw = await self._server.handle_rpc(json.dumps(dict(envelope), ensure_ascii=False))
        if not raw:
            raise A2ATransportError("对方返回空响应：A2A 请求不该被当成通知")
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise A2ATransportError(f"响应不是合法 JSON：{raw[:120]!r}") from exc
        if not isinstance(parsed, Mapping):
            raise A2ATransportError(f"响应应为 JSON 对象，当前为 {type(parsed).__name__}")
        return parsed


#: 补充信息的回调：拿到停滞的任务，返回用户补的一句话。
InputHandler = Callable[[Task], Awaitable[str]]


class A2AClient:
    """A2A 客户端。三方法 + 六态消费 + 状态观察。"""

    __slots__ = ("_name", "_next_id", "_transport")

    def __init__(self, transport: A2ATransport, *, name: str = "a2a") -> None:
        if not callable(getattr(transport, "call", None)):
            raise TypeError("transport 必须实现 async call(envelope) -> response")
        if not name or not str(name).strip():
            raise ValueError("name 不能为空：日志与错误信息都要靠它指明是哪个对端")
        self._transport = transport
        self._name = str(name).strip()
        self._next_id = 0

    @property
    def name(self) -> str:
        return self._name

    # ------------------------------------------------------------------ 原始调用
    async def call(self, method: str, params: Optional[Mapping[str, Any]] = None) -> Any:
        """发一个 JSON-RPC 方法调用，返回 ``result``。"""
        self._next_id += 1
        envelope = {
            "jsonrpc": "2.0",
            "id": self._next_id,
            "method": method,
            "params": dict(params or {}),
        }
        try:
            response = await self._transport.call(envelope)
        except A2AClientError:
            raise
        except Exception as exc:  # noqa: BLE001 - 传输层什么都能抛，统一成传输错误
            raise A2ATransportError(
                f"请求 {method!r} 发到 {self._name} 失败：{type(exc).__name__}: {exc}"
            ) from exc

        error = response.get("error")
        if isinstance(error, Mapping):
            code = int(error.get("code", -32603))
            if code == -32601:
                raise A2AMethodUnsupportedError(
                    f"{self._name} 不支持 {method!r}：{error.get('message')}"
                )
            raise A2ARemoteError(
                code, str(error.get("message") or "未知错误"), data=error.get("data")
            )
        return response.get("result")

    # ------------------------------------------------------------------ 三方法
    async def send(
        self,
        text: str,
        *,
        task_id: Optional[str] = None,
        context_id: Optional[str] = None,
    ) -> Task:
        """发一条消息。``task_id`` 给了就是给 ``input-required`` 的任务补输入。"""
        if not text or not text.strip():
            raise A2AClientError("send 的文本不能为空：空消息在协议里没有含义")
        message = Message(
            role=A2ARole.USER,
            parts=(TextPart(text=text),),
            message_id=uuid.uuid4().hex,
            task_id=task_id,
            context_id=context_id,
        )
        result = await self.call("message/send", {"message": message.to_dict()})
        return self._task(result, "message/send")

    async def get(self, task_id: str) -> Task:
        result = await self.call("tasks/get", {"id": task_id})
        return self._task(result, "tasks/get")

    async def cancel(self, task_id: str) -> Task:
        result = await self.call("tasks/cancel", {"id": task_id})
        return self._task(result, "tasks/cancel")

    # ------------------------------------------------------------------ 六态消费
    async def run(
        self,
        text: str,
        *,
        on_input_required: Optional[InputHandler] = None,
        max_rounds: int = 8,
        interval: float = 0.05,
        timeout: float = 30.0,
        context_id: Optional[str] = None,
    ) -> Task:
        """跑到终态并返回。

        六个状态各有明确处置，一个都不能省：

        - ``completed`` / ``failed`` / ``canceled``：终态，返回
        - ``input-required``：调 ``on_input_required`` 拿补充信息，带 ``task_id`` 续发
        - ``submitted`` / ``working``：还没出结果，等一轮再 ``tasks/get``
        """
        if on_input_required is None:
            pass  # 允许不传：真的卡住了会在这里报明确错误，而不是死循环
        task = await self.send(text, context_id=context_id)
        deadline = asyncio.get_running_loop().time() + timeout

        for _ in range(max_rounds):
            if task.is_terminal:
                return task
            if asyncio.get_running_loop().time() > deadline:
                raise A2AClientError(
                    f"任务 {task.id} 在 {timeout}s 内没到终态（当前 {task.state.value}）："
                    "要么对端卡住，要么 timeout 设小了"
                )
            if task.state is TaskState.INPUT_REQUIRED:
                if on_input_required is None:
                    raise A2AClientError(
                        f"任务 {task.id} 停在 input-required，但没有提供 on_input_required："
                        f"对端问的是「{_last_text(task)}」"
                    )
                answer = await on_input_required(task)
                task = await self.send(answer, task_id=task.id)
                continue
            # submitted / working：给对端一点时间，再问
            await asyncio.sleep(interval)
            task = await self.get(task.id)

        raise A2AClientError(
            f"任务 {task.id} 在 {max_rounds} 轮内没收敛（当前 {task.state.value}）："
            "状态在 submitted/working 之间反复，通常是对端执行器没有推进状态"
        )

    async def watch(
        self,
        task_id: str,
        *,
        interval: float = 0.05,
        timeout: float = 30.0,
    ) -> AsyncIterator[Task]:
        """观察一个任务：状态**变化**时吐一次，终态后结束。

        只在变化时吐：每次都吐会让调用方看到一串重复状态，SSE 也一样。
        """
        deadline = asyncio.get_running_loop().time() + timeout
        last_state: Optional[TaskState] = None
        while True:
            task = await self.get(task_id)
            if task.state is not last_state:
                last_state = task.state
                yield task
            if task.is_terminal:
                return
            if asyncio.get_running_loop().time() > deadline:
                raise A2AClientError(
                    f"观察任务 {task_id} 超过 {timeout}s 仍未结束（当前 {task.state.value}）"
                )
            await asyncio.sleep(interval)

    async def stream(
        self,
        text: str,
        *,
        on_input_required: Optional[InputHandler] = None,
        interval: float = 0.05,
        timeout: float = 30.0,
    ) -> AsyncIterator[Task]:
        """``message:stream`` 的消费侧。

        **传输支持真 SSE 时走真流，否则降级为轮询**——降级是显式写在文档里的行为，
        不是偷偷换了语义：两者吐的都是「状态变化事件」，只是延迟不同。

        服务端当前只实现了三个同步方法（``message/send`` / ``tasks/get`` /
        ``tasks/cancel``），所以同进程场景走的就是轮询。宿主接真 SSE 时，给 transport
        加一个 ``stream(envelope) -> AsyncIterator[Mapping]`` 即可，本方法会优先用它。
        """
        streamer = getattr(self._transport, "stream", None)
        task = await self.send(text)
        if callable(streamer):
            async for event in streamer({"task": task.to_dict()}):
                yield self._task(event.get("task") or event, "message/stream")
            return

        # 降级：先吐这一条（它是 send 的结果，不该丢），再按状态变化继续
        yield task
        if task.is_terminal:
            return
        while True:
            if task.state is TaskState.INPUT_REQUIRED:
                if on_input_required is None:
                    return
                task = await self.send(await on_input_required(task), task_id=task.id)
                yield task
                if task.is_terminal:
                    return
                continue
            try:
                async for latest in self.watch(task.id, interval=interval, timeout=timeout):
                    task = latest
                    yield task
                    if task.is_terminal:
                        return
            except A2AClientError:
                # watch 超时：把最后一次看到的状态交出去，交给调用方决定
                return

    # ------------------------------------------------------------------ 内部
    def _task(self, result: Any, method: str) -> Task:
        if not isinstance(result, Mapping):
            raise A2AClientError(
                f"{method} 的 result 应为 Task 对象，当前为 {type(result).__name__}"
            )
        try:
            return Task.from_dict(result)
        except Exception as exc:  # noqa: BLE001 - 对方给的形状不对，是协议错
            raise A2AClientError(
                f"{method} 返回的 Task 无法解析：{type(exc).__name__}: {exc}"
            ) from exc


def _last_text(task: Task) -> str:
    """任务里最后一条对方消息的文本，用于错误提示里带上「它到底问了什么」。"""
    for message in reversed(task.history):
        if message.role is not A2ARole.USER:
            return message.text or "（无文本）"
    return "（无消息）"
