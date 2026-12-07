"""A2A 客户端侧（Q-27）。

门禁断言：**SDK 起两个 app**（A 的客户端 ↔ B 的 server），跑通一次 ``input-required``
往返——暂停 → 补信息 → 继续 → 终态。

其余是「六态各有明确处置」与「三类错误分得开」：终端态照常返回、``input-required`` 才
回调、``working`` 继续等；远端业务错（-32001 起）与传输失败必须能被分开处理。
"""

from __future__ import annotations

import itertools
from typing import Any, List, Mapping, Optional

import pytest

from apexpilot.gateway.a2a import (
    A2AClient,
    A2AClientError,
    A2AMethodUnsupportedError,
    A2ARemoteError,
    A2ARole,
    A2AServer,
    A2ATransportError,
    AgentCard,
    AgentSkill,
    InProcessTransport,
    Message,
    Task,
    TaskState,
    TextPart,
    advance,
)


def card() -> AgentCard:
    return AgentCard(
        name="b-agent",
        description="B 端的 Agent",
        version="1",
        url="https://example.com/a2a",
        skills=(AgentSkill(id="echo", name="回声"),),
    )


class EchoExecutor:
    """第一次要求补充信息，补充后完成。``ask=False`` 时一次做完。"""

    def __init__(self, *, ask: bool = True, stay_working: bool = False) -> None:
        self.ask = ask
        self.stay_working = stay_working
        self._asked = False
        self.calls = 0
        self.seen: List[TaskState] = []

    async def execute(self, task: Task) -> Task:
        self.calls += 1
        self.seen.append(task.state)
        if self.stay_working:
            return task  # 停在 working，交给 tasks/cancel 去推
        if self.ask and not self._asked:
            self._asked = True
            return advance(
                task,
                TaskState.INPUT_REQUIRED,
                message=Message(
                    role=A2ARole.AGENT,
                    parts=(TextPart(text="请问是哪个城市？"),),
                    message_id="ask-1",
                ),
            )
        return advance(
            task,
            TaskState.COMPLETED,
            message=Message(
                role=A2ARole.AGENT,
                parts=(TextPart(text=f"已收到：{task.history[-1].text}"),),
                message_id="done-1",
            ),
        )


def build(*, ask: bool = True, stay_working: bool = False) -> tuple[A2AClient, A2AServer]:
    seq = itertools.count(1)
    server = A2AServer(
        card=card(),
        executor=EchoExecutor(ask=ask, stay_working=stay_working),
        id_factory=lambda: f"task-{next(seq)}",
    )
    return A2AClient(InProcessTransport(server), name="b-agent"), server


class ScriptedTransport:
    """按脚本回包的传输：用来构造远端/传输层的各类失败。"""

    def __init__(self, *, response: Optional[Mapping[str, Any]] = None, boom: bool = False):
        self.response = response
        self.boom = boom
        self.sent: List[Mapping[str, Any]] = []

    async def call(self, envelope: Mapping[str, Any]) -> Mapping[str, Any]:
        self.sent.append(dict(envelope))
        if self.boom:
            raise RuntimeError("连不上")
        return dict(self.response or {"jsonrpc": "2.0", "id": envelope.get("id"), "result": {}})


# ---------------------------------------------------------------- 门禁：input-required 往返


async def test_input_required_roundtrip_between_two_apps() -> None:
    """A 的客户端 ↔ B 的 server：暂停 → 补信息 → 继续 → 终态。"""
    client, server = build(ask=True)
    asked: List[Task] = []

    async def on_input_required(task: Task) -> str:
        asked.append(task)
        return "上海"

    task = await client.run("天气怎么样", on_input_required=on_input_required)

    assert task.state is TaskState.COMPLETED
    assert len(asked) == 1
    assert asked[0].state is TaskState.INPUT_REQUIRED
    # 历史里能看到完整往返：user → agent（提问）→ user（补充）→ agent（完成）
    assert [message.role for message in task.history] == [
        A2ARole.USER,
        A2ARole.AGENT,
        A2ARole.USER,
        A2ARole.AGENT,
    ]
    assert task.history[1].text == "请问是哪个城市？"
    assert "已收到：上海" in task.history[-1].text
    # 同一个 app（server）里只有一个任务，且它是终态
    assert server.store.get(task.id).state is TaskState.COMPLETED


async def test_run_without_input_handler_fails_loudly() -> None:
    """卡在 input-required 又没人能补信息时，必须报明确错误而不是死等。"""
    client, _ = build(ask=True)

    with pytest.raises(A2AClientError) as excinfo:
        await client.run("天气怎么样")

    assert "input-required" in str(excinfo.value)
    assert "哪个城市" in str(excinfo.value)  # 错误里要带上「它到底问了什么」


async def test_run_returns_immediately_on_terminal() -> None:
    """ask=False：一次就完成，不该多打一次 tasks/get。"""
    client, _ = build(ask=False)
    task = await client.run("你好")
    assert task.state is TaskState.COMPLETED


async def test_cancel_working_task() -> None:
    """停在 working 的任务可以被取消：这是六态里唯一由客户端主动推的场景。"""
    client, _ = build(stay_working=True)
    task = await client.send("跑个长任务")
    assert task.state is TaskState.WORKING

    canceled = await client.cancel(task.id)
    assert canceled.state is TaskState.CANCELED


# ---------------------------------------------------------------- 错误分层


async def test_unknown_task_is_remote_error() -> None:
    client, _ = build()
    with pytest.raises(A2ARemoteError) as excinfo:
        await client.get("不存在的任务")
    assert excinfo.value.rpc_code == -32001
    assert "不存在" in str(excinfo.value)


async def test_unsupported_method_is_its_own_error() -> None:
    """换方法 ≠ 重试：-32601 单独一个类型，调用方才知道该改代码。"""
    transport = ScriptedTransport(
        response={
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32601, "message": "没有这个方法"},
        }
    )
    client = A2AClient(transport, name="x")
    with pytest.raises(A2AMethodUnsupportedError):
        await client.get("any")


async def test_transport_failure_is_not_a_remote_error() -> None:
    client = A2AClient(ScriptedTransport(boom=True), name="x")
    with pytest.raises(A2ATransportError):
        await client.get("any")


async def test_invalid_message_returns_remote_error() -> None:
    """直接发一个没有 message 的请求：服务端按 -32004 拒，客户端原样透出码。"""
    client, _ = build()
    with pytest.raises(A2ARemoteError) as excinfo:
        await client.call("message/send", {})
    assert excinfo.value.rpc_code == -32004


async def test_result_must_be_a_task() -> None:
    """对端回了非 Task 形状：协议错，不能猜成"完成"。"""
    transport = ScriptedTransport(response={"jsonrpc": "2.0", "id": 1, "result": {"不是": "任务"}})
    client = A2AClient(transport, name="x")
    with pytest.raises(A2AClientError):
        await client.get("any")


async def test_empty_text_is_rejected_locally() -> None:
    client, _ = build()
    with pytest.raises(A2AClientError):
        await client.send("   ")


# ---------------------------------------------------------------- 观察


async def test_watch_yields_only_on_change() -> None:
    """状态没变不重复吐：SSE 与轮询都该是这个语义。"""
    client, _ = build(ask=False)
    task = await client.send("你好")

    seen = [item.state async for item in client.watch(task.id, interval=0.01)]
    assert seen == [TaskState.COMPLETED]


async def test_stream_falls_back_to_polling_when_transport_has_no_sse() -> None:
    """传输不支持真流时降级为轮询——降级是显式行为，不是偷换语义。"""
    client, _ = build(ask=False)

    frames = [item.state async for item in client.stream("你好", interval=0.01)]

    assert frames  # 至少有一帧（send 的结果）
    assert frames[-1] is TaskState.COMPLETED


async def test_send_accepts_context_id() -> None:
    """同一个 context 下的多个任务共享上下文：接续对话靠它。"""
    client, server = build(ask=False)
    first = await client.send("第一句", context_id="ctx-1")
    second = await client.send("第二句", context_id="ctx-1")
    assert first.context_id == second.context_id == "ctx-1"
    assert first.id != second.id


async def test_client_validates_transport() -> None:
    with pytest.raises(TypeError):
        A2AClient(object(), name="x")  # type: ignore[arg-type]
