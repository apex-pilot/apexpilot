"""SQLite 参考实现：持久化与并发下的行为。

这些用例的共同点是——**内存版一个都测不到**：

1. 重启后数据还在（内存版重启即空，所以「在」这件事从未被验证过）；
2. 并发追加时 ``seq`` 不重号（内存版单锁串行，读-改-写之间没有别人插进来）；
3. 越权与不存在在持久层仍然不可区分（SQL 里很容易写成「先查 id 再比对归属」）；
4. 任务状态推进后重读拿到的是最新值（``INSERT OR REPLACE`` 而不是 ``INSERT``）。
"""

from __future__ import annotations

import threading

import pytest

from apexpilot.adapters.sqlite import SqliteChatStore, SqliteTaskStore
from apexpilot.gateway.a2a.models import (
    A2ARole,
    Artifact,
    Message,
    Task,
    TaskState,
    TaskStatus,
    TextPart,
)
from apexpilot.kernel.chat import ChatInvalidError, ChatScope, ConversationNotFoundError

SCOPE = ChatScope(tenant_id="acme", owner_id="alice")
OTHER = ChatScope(tenant_id="acme", owner_id="bob")


# ---------------------------------------------------------------- ChatStore
def test_messages_survive_a_reconnect(tmp_path) -> None:
    """重启不丢：这是 A2A / chat 从 beta 升到 stable 的最小前提。"""
    path = str(tmp_path / "chat.db")

    store = SqliteChatStore(path)
    conversation = store.create(SCOPE, title="发布顺序")
    store.append(SCOPE, conversation.id, role="user", text="怎么发？", payload={"role": "user"})
    store.append(
        SCOPE, conversation.id, role="assistant", text="先灰度", payload={"role": "assistant"}
    )
    store.close()

    # 新实例 = 新进程的等价物
    reopened = SqliteChatStore(path)
    try:
        again = reopened.get(SCOPE, conversation.id)
        assert again is not None
        assert again.title == "发布顺序"
        # seq 也要持久化：0 会让下一轮追加从 1 开始，把历史覆盖掉
        assert again.seq == 2
        messages = reopened.page(SCOPE, conversation.id)
        assert [m.text for m in messages] == ["怎么发？", "先灰度"]
        assert [m.seq for m in messages] == [1, 2]
    finally:
        reopened.close()


def test_cursor_paging_does_not_repeat_or_skip(tmp_path) -> None:
    store = SqliteChatStore(str(tmp_path / "chat.db"))
    try:
        conversation = store.create(SCOPE)
        for index in range(7):
            store.append(SCOPE, conversation.id, role="user", text=f"m{index}", payload={})

        seen: list[int] = []
        cursor = 0
        while True:
            page = store.page(SCOPE, conversation.id, after_seq=cursor, limit=3)
            if not page:
                break
            seen.extend(m.seq for m in page)
            cursor = page[-1].seq

        assert seen == list(range(1, 8))
    finally:
        store.close()


def test_concurrent_append_allocates_unique_seq(tmp_path) -> None:
    """并发追加必须拿到互不相同的 seq。

    这是持久化引入的真问题：内存版在单锁里「读 seq → +1 → 写回」，中间没有别人；
    换成数据库后若把分配和插入拆成两个事务，两个线程就会拿到同一个 seq。
    """
    store = SqliteChatStore(str(tmp_path / "chat.db"))
    try:
        conversation = store.create(SCOPE)
        errors: list[BaseException] = []

        def worker(tag: str) -> None:
            try:
                for index in range(5):
                    store.append(
                        SCOPE, conversation.id, role="user", text=f"{tag}-{index}", payload={}
                    )
            except BaseException as exc:  # pragma: no cover - 出异常就是被测行为坏了
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(f"t{i}",)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert errors == []
        messages = store.page(SCOPE, conversation.id, limit=100)
        seqs = [m.seq for m in messages]
        assert len(seqs) == 40
        # 不重号：主键 (conversation_id, seq) 会挡住重复，但先验证业务层拿到的是 1..40
        assert seqs == list(range(1, 41))
    finally:
        store.close()


def test_foreign_scope_cannot_read_or_append(tmp_path) -> None:
    """越权与不存在必须不可区分：先查 id 再比对归属会泄露「这个会话确实存在」。"""
    store = SqliteChatStore(str(tmp_path / "chat.db"))
    try:
        conversation = store.create(SCOPE)
        store.append(SCOPE, conversation.id, role="user", text="私有", payload={})

        assert store.get(OTHER, conversation.id) is None
        with pytest.raises(ConversationNotFoundError):
            store.page(OTHER, conversation.id)
        with pytest.raises(ConversationNotFoundError):
            store.append(OTHER, conversation.id, role="user", text="插队", payload={})
    finally:
        store.close()


def test_explicit_id_conflict_is_rejected(tmp_path) -> None:
    store = SqliteChatStore(str(tmp_path / "chat.db"))
    try:
        store.create(SCOPE, conversation_id="conv-fixed")
        with pytest.raises(ChatInvalidError):
            store.create(SCOPE, conversation_id="conv-fixed")
        # 跨 scope 撞同一个 id 也不许覆盖
        with pytest.raises(ChatInvalidError):
            store.create(OTHER, conversation_id="conv-fixed")
    finally:
        store.close()


def test_non_serializable_payload_is_rejected_before_writing(tmp_path) -> None:
    store = SqliteChatStore(str(tmp_path / "chat.db"))
    try:
        conversation = store.create(SCOPE)
        with pytest.raises(ChatInvalidError):
            store.append(SCOPE, conversation.id, role="user", text="x", payload={"bad": object()})
        # 拒掉之后不该留下半条消息
        assert store.page(SCOPE, conversation.id) == ()
    finally:
        store.close()


# ---------------------------------------------------------------- TaskStore
def _task(state: TaskState = TaskState.COMPLETED, *, text: str = "好") -> Task:
    return Task(
        id="task-1",
        context_id="ctx-1",
        status=TaskStatus(state=state),
        history=(Message(role=A2ARole.USER, parts=(TextPart(text="你好"),)),),
        artifacts=(Artifact(name="answer", parts=(TextPart(text=text),)),),
        metadata={"trace": "t-1"},
    )


def test_task_survives_a_reconnect_with_full_structure(tmp_path) -> None:
    """任务必须整体还原：history / artifacts / metadata 丢一层都不会报错，只会悄悄少东西。"""
    path = str(tmp_path / "a2a.db")

    store = SqliteTaskStore(path)
    store.put(_task())
    store.close()

    reopened = SqliteTaskStore(path)
    try:
        restored = reopened.get("task-1")
        assert restored is not None
        assert restored.state is TaskState.COMPLETED
        assert restored.context_id == "ctx-1"
        assert [message.role for message in restored.history] == [A2ARole.USER]
        assert restored.artifacts[0].parts[0].text == "好"
        assert dict(restored.metadata) == {"trace": "t-1"}
        assert len(reopened) == 1
    finally:
        reopened.close()


def test_task_state_advance_is_persisted(tmp_path) -> None:
    """同一个 task_id 会被反复写（状态推进），重读必须是最新的一条。"""
    store = SqliteTaskStore(str(tmp_path / "a2a.db"))
    try:
        store.put(_task(TaskState.SUBMITTED))
        store.put(_task(TaskState.WORKING))
        store.put(_task(TaskState.COMPLETED))

        assert len(store) == 1, "同一 id 不该攒出多行"
        assert store.get("task-1").state is TaskState.COMPLETED  # type: ignore[union-attr]
    finally:
        store.close()


def test_list_by_context_filters_and_orders(tmp_path) -> None:
    store = SqliteTaskStore(str(tmp_path / "a2a.db"))
    try:
        store.put(_task())
        store.put(
            Task(
                id="task-2",
                context_id="ctx-1",
                status=TaskStatus(state=TaskState.WORKING),
            )
        )
        store.put(
            Task(
                id="task-3",
                context_id="ctx-other",
                status=TaskStatus(state=TaskState.COMPLETED),
            )
        )

        assert [t.id for t in store.list_by_context("ctx-1")] == ["task-1", "task-2"]
        assert [t.id for t in store.list_all()] == ["task-1", "task-2", "task-3"]
    finally:
        store.close()


def test_input_required_task_round_trips(tmp_path) -> None:
    """``input-required`` 强制要求带 agent 消息——反序列化后这条约束仍要成立。"""
    store = SqliteTaskStore(str(tmp_path / "a2a.db"))
    try:
        task = Task(
            id="task-ask",
            context_id="ctx-1",
            status=TaskStatus(
                state=TaskState.INPUT_REQUIRED,
                message=Message(role=A2ARole.AGENT, parts=(TextPart(text="要发布哪个环境？"),)),
            ),
        )
        store.put(task)

        restored = store.get("task-ask")
        assert restored is not None
        assert restored.state is TaskState.INPUT_REQUIRED
        assert restored.status.message is not None
        assert restored.status.message.parts[0].text == "要发布哪个环境？"
    finally:
        store.close()
