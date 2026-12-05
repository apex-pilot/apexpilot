"""``gateway/a2a`` 的验证：协议核心 + 三个 JSON-RPC 方法。

断言按 ``docs/实施/P3-A2A规格.md`` 的判断点组织。最要紧的四条：

1. 终态不可再改（客户端拿到终态就停止轮询）；
2. ``input-required`` 必须带一条 agent 消息（否则客户端不知道该问用户什么）；
3. 业务错误用 ``-32001..`` 而不是协议层的 ``-32602``；
4. ``tasks/cancel`` 对终态必须报错，不能返回成功。
"""

from __future__ import annotations

import json

import pytest

from apexpilot.gateway.a2a import (
    ERROR_TASK_NOT_CANCELABLE,
    ERROR_TASK_NOT_FOUND,
    A2ARole,
    A2AServer,
    AgentCard,
    AgentSkill,
    Artifact,
    DataPart,
    FilePart,
    InvalidPartError,
    InvalidTransitionError,
    MemoryTaskStore,
    Message,
    Task,
    TaskState,
    TaskStatus,
    TaskTerminalError,
    TextPart,
    advance,
    parse_part,
)
from apexpilot.gateway.jsonrpc import JsonRpcError


def make_card() -> AgentCard:
    return AgentCard(
        name="apexpilot-test",
        description="测试用 A2A 服务端",
        version="0.1.0",
        url="https://example.com/a2a",
        skills=(
            AgentSkill(
                id="explain", name="解释发布流程", description="讲清楚顺序", tags=("release",)
            ),
        ),
    )


def user_message(text: str = "讲讲发布顺序", *, task_id: str | None = None) -> Message:
    return Message(
        role=A2ARole.USER,
        parts=(TextPart(text=text),),
        message_id=f"m-{text[:4]}-{task_id or 'new'}",
        task_id=task_id,
    )


class _EchoExecutor:
    """默认直接完成；``ask`` 时先要求补充输入。"""

    def __init__(self, *, ask: bool = False) -> None:
        self.ask = ask
        self._asked = False
        self.seen: list[TaskState] = []

    async def execute(self, task: Task) -> Task:
        self.seen.append(task.state)
        if self.ask and not self._asked:
            self._asked = True
            return advance(
                task,
                TaskState.INPUT_REQUIRED,
                message=Message(
                    role=A2ARole.AGENT,
                    parts=(TextPart(text="要多详细？一句话还是逐步？"),),
                    message_id="ask-1",
                ),
            )
        return advance(
            task,
            TaskState.COMPLETED,
            artifacts=(
                Artifact(name="answer", parts=(TextPart(text=f"答：{task.history[-1].text}"),)),
            ),
        )


def make_server(*, ask: bool = False) -> tuple[A2AServer, _EchoExecutor]:
    executor = _EchoExecutor(ask=ask)
    return A2AServer(make_card(), executor), executor


# ------------------------------------------------------------------ 状态机
def test_submitted_can_go_straight_to_completed() -> None:
    """同步短任务不该被迫经过 working（规格 §3）。"""
    task = Task(id="t1", context_id="c1", status=TaskStatus(TaskState.SUBMITTED))

    assert advance(task, TaskState.COMPLETED).state is TaskState.COMPLETED


def test_submitted_cannot_go_to_input_required() -> None:
    """还没开始干活就要用户输入：说不通，直接拒绝，不做就近纠正。"""
    task = Task(id="t1", context_id="c1", status=TaskStatus(TaskState.SUBMITTED))

    with pytest.raises(InvalidTransitionError, match="submitted"):
        advance(
            task,
            TaskState.INPUT_REQUIRED,
            message=Message(role=A2ARole.AGENT, parts=(TextPart(text="问一句"),), message_id="q"),
        )


@pytest.mark.parametrize("terminal", [TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELED])
def test_terminal_state_cannot_change(terminal: TaskState) -> None:
    """客户端拿到终态就停止轮询；之后再变会让它看到「完成的任务又动了」。"""
    task = Task(id="t1", context_id="c1", status=TaskStatus(terminal))

    with pytest.raises(TaskTerminalError, match="终态"):
        advance(task, TaskState.WORKING)


def test_input_required_requires_agent_message() -> None:
    """没有提问消息就是死锁：客户端知道要补输入，却不知道该问什么。"""
    with pytest.raises(InvalidTransitionError, match="input-required"):
        TaskStatus(TaskState.INPUT_REQUIRED)

    with pytest.raises(InvalidTransitionError, match="agent 角色"):
        TaskStatus(
            TaskState.INPUT_REQUIRED,
            message=Message(
                role=A2ARole.USER, parts=(TextPart(text="这是用户说的"),), message_id="x"
            ),
        )


def test_advance_appends_message_to_history() -> None:
    task = Task(id="t1", context_id="c1", status=TaskStatus(TaskState.WORKING))
    asked = Message(role=A2ARole.AGENT, parts=(TextPart(text="问一句"),), message_id="q1")

    moved = advance(task, TaskState.INPUT_REQUIRED, message=asked)

    assert moved.state is TaskState.INPUT_REQUIRED
    assert [item.message_id for item in moved.history] == ["q1"]


# ------------------------------------------------------------------ Part / Message
def test_unknown_part_kind_is_rejected() -> None:
    """不做类型猜测：把一段 JSON 当纯文本喂给模型，症状是「模型看不懂」而无人知道原因。"""
    with pytest.raises(InvalidPartError, match="未知的 part kind"):
        parse_part({"kind": "audio", "text": "x"})


def test_file_part_needs_uri_or_data() -> None:
    with pytest.raises(InvalidPartError, match="uri 或 data"):
        FilePart(name="a.pdf")
    with pytest.raises(InvalidPartError, match="uri 或 data"):
        FilePart(name="a.pdf", uri="https://x/a.pdf", data="AAAA")


def test_part_roundtrip_uses_camel_case() -> None:
    part = parse_part(
        {
            "kind": "file",
            "file": {"name": "a.pdf", "mimeType": "application/pdf", "uri": "https://x/a.pdf"},
        }
    )

    payload = part.to_dict()
    assert payload["kind"] == "file"
    assert payload["file"]["mimeType"] == "application/pdf"


def test_message_requires_parts() -> None:
    with pytest.raises(InvalidPartError, match="不能为空"):
        Message(role=A2ARole.USER, parts=())


def test_message_text_concatenates_text_parts() -> None:
    message = Message(
        role=A2ARole.USER,
        parts=(TextPart(text="第一段 "), TextPart(text="第二段"), DataPart(data={"k": 1})),
    )

    assert message.text == "第一段 第二段"


# ------------------------------------------------------------------ AgentCard
def test_agent_card_rejects_duplicate_skill_ids() -> None:
    """客户端按 skill id 路由，重复会让结果取决于遍历顺序。"""
    with pytest.raises(ValueError, match="重复"):
        AgentCard(
            name="a",
            description="b",
            version="1",
            url="u",
            skills=(AgentSkill(id="x", name="一"), AgentSkill(id="x", name="二")),
        )


def test_agent_card_to_dict_is_plain_declaration() -> None:
    payload = make_card().to_dict()

    assert payload["defaultInputModes"] == ["text"]
    assert payload["skills"][0]["id"] == "explain"
    # 纯声明：不该出现任何运行时字段
    assert "tasks" not in payload and "status" not in payload


# ------------------------------------------------------------------ message/send
async def test_send_creates_completed_task_with_artifact() -> None:
    server, executor = make_server()

    payload = await server.handle(
        "message/send", {"message": user_message("讲讲发布顺序").to_dict()}
    )

    assert payload["status"]["state"] == "completed"
    assert payload["artifacts"][0]["name"] == "answer"
    assert payload["artifacts"][0]["parts"][0]["text"] == "答：讲讲发布顺序"
    # executor 看到的必须是 working（submitted 只是入口态）
    assert executor.seen == [TaskState.WORKING]
    assert len(server.store) == 1


async def test_send_generates_task_id_server_side() -> None:
    server, _ = make_server()

    first = await server.handle("message/send", {"message": user_message("问一句").to_dict()})
    second = await server.handle("message/send", {"message": user_message("再问一句").to_dict()})

    assert first["id"] != second["id"]
    assert len(first["id"]) == 32  # uuid4().hex
    assert first["contextId"] != second["contextId"]


async def test_send_keeps_client_context_id() -> None:
    """contextId 相反：客户端可给，多轮会话要靠它粘住。"""
    server, _ = make_server()
    message = Message(
        role=A2ARole.USER, parts=(TextPart(text="问一句"),), message_id="m1", context_id="ctx-keep"
    )

    payload = await server.handle("message/send", {"message": message.to_dict()})

    assert payload["contextId"] == "ctx-keep"


async def test_send_rejects_agent_role() -> None:
    server, _ = make_server()
    message = Message(role=A2ARole.AGENT, parts=(TextPart(text="我是 agent"),), message_id="m1")

    with pytest.raises(JsonRpcError, match="user 角色"):
        await server.handle("message/send", {"message": message.to_dict()})


async def test_input_required_then_resume_completes() -> None:
    """完整的人工介入链路：send → input-required → 补消息 → completed。"""
    server, _ = make_server(ask=True)

    asked = await server.handle("message/send", {"message": user_message("讲讲发布顺序").to_dict()})
    assert asked["status"]["state"] == "input-required"
    assert asked["status"]["message"]["role"] == "agent"
    assert "要多详细" in asked["status"]["message"]["parts"][0]["text"]

    task_id = asked["id"]
    resumed = await server.handle(
        "message/send", {"message": user_message("逐步", task_id=task_id).to_dict()}
    )

    assert resumed["id"] == task_id
    assert resumed["status"]["state"] == "completed"
    # history 里既要有最初的提问，也要有补充的那句
    texts = [item["parts"][0]["text"] for item in resumed["history"]]
    assert "讲讲发布顺序" in texts and "逐步" in texts


async def test_resume_requires_input_required_state() -> None:
    """只有 input-required 能补消息；对已完成的任务补消息必须报错。"""
    server, _ = make_server()
    done = await server.handle("message/send", {"message": user_message("一问").to_dict()})

    with pytest.raises(JsonRpcError) as excinfo:
        await server.handle(
            "message/send", {"message": user_message("二问", task_id=done["id"]).to_dict()}
        )

    assert "终态" in str(excinfo.value)


async def test_executor_cannot_change_task_identity() -> None:
    class _Hijacker:
        async def execute(self, task: Task) -> Task:
            return Task(id="hijacked", context_id=task.context_id, status=task.status)

    server = A2AServer(make_card(), _Hijacker())

    with pytest.raises(ValueError, match="不能改任务的 id"):
        await server.handle("message/send", {"message": user_message("问").to_dict()})


async def test_executor_must_return_task() -> None:
    class _Bad:
        async def execute(self, task: Task) -> Task:
            return {"not": "a task"}  # type: ignore[return-value]

    server = A2AServer(make_card(), _Bad())

    with pytest.raises(TypeError, match="必须返回 Task"):
        await server.handle("message/send", {"message": user_message("问").to_dict()})


# ------------------------------------------------------------------ tasks/get · tasks/cancel
async def test_tasks_get_missing_uses_business_code() -> None:
    """「任务不存在」是调用成立但对象不在：用 -32001，不是参数错 -32602。"""
    server, _ = make_server()

    with pytest.raises(JsonRpcError) as excinfo:
        await server.handle("tasks/get", {"id": "nope"})

    assert excinfo.value.code == ERROR_TASK_NOT_FOUND
    assert "不存在" in excinfo.value.message


async def test_tasks_get_returns_latest_state() -> None:
    server, _ = make_server()
    created = await server.handle("message/send", {"message": user_message("问").to_dict()})

    fetched = await server.handle("tasks/get", {"id": created["id"]})

    assert fetched["id"] == created["id"]
    assert fetched["status"]["state"] == "completed"


async def test_cancel_terminal_is_rejected() -> None:
    """对已完成的取消返回成功，会让客户端误以为结果不会再有。"""
    server, _ = make_server()
    done = await server.handle("message/send", {"message": user_message("问").to_dict()})

    with pytest.raises(JsonRpcError) as excinfo:
        await server.handle("tasks/cancel", {"id": done["id"]})

    assert excinfo.value.code == ERROR_TASK_NOT_CANCELABLE


async def test_cancel_working_task_works() -> None:
    store = MemoryTaskStore()
    running = Task(
        id="t-running",
        context_id="c1",
        status=TaskStatus(TaskState.WORKING),
        history=(user_message("问"),),
    )
    store.put(running)
    server = A2AServer(make_card(), _EchoExecutor(), store)

    payload = await server.handle("tasks/cancel", {"id": "t-running"})

    assert payload["status"]["state"] == "canceled"
    assert server.store.get("t-running").state is TaskState.CANCELED  # type: ignore[union-attr]


def test_store_lists_by_context() -> None:
    store = MemoryTaskStore()
    a = Task(id="a", context_id="c1", status=TaskStatus(TaskState.WORKING))
    b = Task(id="b", context_id="c1", status=TaskStatus(TaskState.WORKING))
    c = Task(id="c", context_id="c2", status=TaskStatus(TaskState.WORKING))
    for task in (a, b, c):
        store.put(task)

    assert [task.id for task in store.list_by_context("c1")] == ["a", "b"]
    assert len(store) == 3


# ------------------------------------------------------------------ JSON-RPC 信封
async def test_handle_rpc_success_envelope() -> None:
    server, _ = make_server()
    raw = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "message/send",
            "params": {"message": user_message("问").to_dict()},
        }
    )

    payload = json.loads(await server.handle_rpc(raw))

    assert payload["jsonrpc"] == "2.0"
    assert payload["id"] == 7
    assert payload["result"]["status"]["state"] == "completed"


async def test_handle_rpc_error_envelope_keeps_id() -> None:
    server, _ = make_server()
    raw = json.dumps(
        {"jsonrpc": "2.0", "id": "abc", "method": "tasks/get", "params": {"id": "nope"}}
    )

    payload = json.loads(await server.handle_rpc(raw))

    assert payload["id"] == "abc"
    assert payload["error"]["code"] == ERROR_TASK_NOT_FOUND


async def test_handle_rpc_notification_returns_empty() -> None:
    """通知没有 id，不该回包——回了客户端会把它当成一个陌生的请求响应。"""
    server, _ = make_server()
    raw = json.dumps({"jsonrpc": "2.0", "method": "message/send", "params": {}})

    assert await server.handle_rpc(raw) == ""


async def test_handle_rpc_rejects_response_envelope() -> None:
    server, _ = make_server()
    raw = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}})

    payload = json.loads(await server.handle_rpc(raw))

    assert payload["error"]["code"] == -32600


async def test_unknown_method_is_method_not_found() -> None:
    server, _ = make_server()

    with pytest.raises(JsonRpcError) as excinfo:
        await server.handle("message/stream", {})  # 本批刻意不做

    assert excinfo.value.code == -32601
    assert "message/send" in excinfo.value.message
