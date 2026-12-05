"""对话模块：只追加、游标翻页、越权不可见、流式落库口径。

这里的断言刻意贴判断点写（见 ``docs/实施/P3-Chat规格.md``）：能改的消息、会重/
漏的翻页、能枚举的 403，都是「实现看起来对、用起来出人命」的那一类问题。
"""

from __future__ import annotations

import asyncio

import pytest

from apexpilot.agentkit.agent import Agent, AgentEvent, EventType
from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import BaseModelProvider, ModelChunk, Usage
from apexpilot.kernel.chat import (
    MAX_PAGE_SIZE,
    ChatInvalidError,
    ChatMessage,
    ChatScope,
    ChatStore,
    ConversationNotFoundError,
    InMemoryChatStore,
)
from apexpilot.modules.chat import ChatService
from apexpilot.modules.chat.service import HISTORY_WINDOW

ALICE = ChatScope(tenant_id="acme", owner_id="alice")
BOB = ChatScope(tenant_id="acme", owner_id="bob")
OTHER_TENANT = ChatScope(tenant_id="globex", owner_id="alice")


class _PlainProvider(BaseModelProvider):
    """一轮就答完的假模型（不调工具，够用来验证落库口径）。"""

    @property
    def model_id(self) -> str:
        return "test/plain"

    async def _astream(self, messages, *, tools=(), **options):
        yield ModelChunk(delta_text="好的，我记住了")
        yield ModelChunk(usage=Usage(input_tokens=3, output_tokens=5), finish_reason="stop")


def _agent() -> Agent:
    return Agent(name="chat-test", instructions="尽量简短地回答。", model=_PlainProvider())


def _service() -> ChatService:
    return ChatService(InMemoryChatStore())


# ---------------------------------------------------------------- 判断点 1：只追加
def test_store_has_no_way_to_edit_or_delete_a_message() -> None:
    """协议上就不给改删：不是「暂未实现」，是有意不提供。"""
    store = InMemoryChatStore()

    for forbidden in ("update", "update_message", "delete", "delete_message", "edit"):
        assert not hasattr(store, forbidden), f"store 不该有 {forbidden}"


def test_protocol_only_requires_the_five_read_write_methods() -> None:
    """任何实现只要凑齐五个方法就算 ChatStore，宿主接表时不用实现一堆可选方法。"""
    methods = {
        name
        for name in dir(ChatStore)
        if not name.startswith("_") and callable(getattr(ChatStore, name, None))
    }

    assert methods == {"create", "get", "list", "append", "page"}
    assert isinstance(InMemoryChatStore(), ChatStore)


# ---------------------------------------------------------------- 会话
def test_create_and_get_conversation() -> None:
    service = _service()

    conversation = service.create(ALICE, title="发布流程")

    assert conversation.id.startswith("conv-")
    assert conversation.seq == 0
    assert conversation.scope == ALICE
    assert service.get(ALICE, conversation.id).id == conversation.id


def test_explicit_id_collision_is_refused_not_overwritten() -> None:
    """撞 id 时覆盖等于把别人的历史抹掉，必须报错。"""
    service = _service()
    service.create(ALICE, conversation_id="conv-fixed")

    with pytest.raises(ChatInvalidError, match="已存在"):
        service.create(ALICE, conversation_id="conv-fixed")


def test_list_returns_only_my_conversations() -> None:
    service = _service()
    service.create(ALICE, title="a1")
    service.create(BOB, title="b1")
    service.create(OTHER_TENANT, title="跨租户同名")

    titles = [c.title for c in service.list(ALICE)]

    assert titles == ["a1"]


# ---------------------------------------------------------------- 判断点 3：越权
def test_other_owner_cannot_read_the_conversation() -> None:
    service = _service()
    conversation = service.create(ALICE)

    with pytest.raises(ConversationNotFoundError):
        service.get(BOB, conversation.id)


def test_same_owner_in_another_tenant_cannot_read_it() -> None:
    """只按 owner 隔离会串：两个租户里都有 alice 是常态。"""
    service = _service()
    conversation = service.create(ALICE)

    with pytest.raises(ConversationNotFoundError):
        service.get(OTHER_TENANT, conversation.id)


def test_cannot_append_into_someone_elses_conversation() -> None:
    service = _service()
    conversation = service.create(ALICE)

    with pytest.raises(ConversationNotFoundError):
        service.append(BOB, conversation.id, Message.user("插一句"))


def test_store_get_returns_none_for_a_foreign_conversation() -> None:
    """store 层不抛错、只返回 None：区分「查得到吗」与「能不能用」。"""
    store = InMemoryChatStore()
    conversation = store.create(ALICE)

    assert store.get(BOB, conversation.id) is None
    assert store.get(ALICE, conversation.id) is not None


# ---------------------------------------------------------------- 判断点 2：游标翻页
def test_pages_are_continuous_and_never_repeat() -> None:
    """并发写入下 offset 会重/漏，seq 游标不会。"""
    service = _service()
    conversation = service.create(ALICE)
    for index in range(25):
        service.append(ALICE, conversation.id, Message.user(f"m{index}"))

    seen: list[int] = []
    cursor = 0
    for _ in range(3):
        page = service.page(ALICE, conversation.id, after_seq=cursor, limit=10)
        seen.extend(message.seq for message in page.messages)
        cursor = page.next_after

    assert seen == list(range(1, 26))
    assert len(set(seen)) == 25


def test_has_more_flips_exactly_at_the_last_page() -> None:
    service = _service()
    conversation = service.create(ALICE)
    for index in range(15):
        service.append(ALICE, conversation.id, Message.user(f"m{index}"))

    first = service.page(ALICE, conversation.id, limit=10)
    second = service.page(ALICE, conversation.id, after_seq=first.next_after, limit=10)

    assert first.has_more is True
    assert second.has_more is False
    assert len(second.messages) == 5


def test_seq_is_assigned_by_store_and_ignores_a_forged_one() -> None:
    """调用方给不了 seq：伪造的 seq 不能把消息插进历史中间。"""
    service = _service()
    conversation = service.create(ALICE)
    service.append(ALICE, conversation.id, Message.user("第一"))

    forged = ChatMessage(seq=0, role="user", text="想插队", payload={}, created_at="")
    # 根本没有入口收 ChatMessage，只有 append(Message) —— 这正是设计意图
    assert not hasattr(service, "insert")

    second = service.append(ALICE, conversation.id, Message.user("第二"))
    assert second.seq == 2
    assert forged.seq == 0


def test_page_rejects_bad_cursor_and_limit() -> None:
    service = _service()
    conversation = service.create(ALICE)

    with pytest.raises(ChatInvalidError):
        service.page(ALICE, conversation.id, limit=0)
    with pytest.raises(ChatInvalidError):
        service.page(ALICE, conversation.id, limit=MAX_PAGE_SIZE + 1)
    with pytest.raises(ChatInvalidError):
        service.page(ALICE, conversation.id, after_seq=-1)


# ---------------------------------------------------------------- 消息内容
def test_unknown_role_is_refused_before_it_is_stored() -> None:
    store = InMemoryChatStore()
    conversation = store.create(ALICE)

    with pytest.raises(ChatInvalidError, match="未知的消息角色"):
        store.append(ALICE, conversation.id, role="wizard", text="x", payload={})


def test_payload_must_be_json_serialisable() -> None:
    """写库时就拦住：半截写入比直接拒绝难查得多。"""
    store = InMemoryChatStore()
    conversation = store.create(ALICE)

    with pytest.raises(ChatInvalidError, match="JSON"):
        store.append(
            ALICE,
            conversation.id,
            role="user",
            text="x",
            payload={"bad": object()},
        )


def test_payload_is_copied_so_later_mutation_cannot_rewrite_history() -> None:
    store = InMemoryChatStore()
    conversation = store.create(ALICE)
    payload = {"role": "user", "content": [{"kind": "text", "text": "原文"}]}

    store.append(ALICE, conversation.id, role="user", text="原文", payload=payload)
    payload["content"][0]["text"] = "被改了"

    stored = store.page(ALICE, conversation.id)[0]
    assert stored.payload["content"][0]["text"] == "原文"


def test_messages_round_trip_back_into_agent_messages() -> None:
    """落库的 payload 必须能原样还原成 Message 喂给 Agent，否则历史是死的。"""
    service = _service()
    conversation = service.create(ALICE)
    original = Message.user("把发布顺序讲一遍")
    service.append(ALICE, conversation.id, original)

    restored = service.messages(ALICE, conversation.id)

    assert len(restored) == 1
    assert restored[0].role is original.role
    assert restored[0].text == "把发布顺序讲一遍"


# ---------------------------------------------------------------- 判断点 5：流式
def test_stream_chat_appends_user_then_assistant() -> None:
    service = _service()
    conversation = service.create(ALICE)

    async def run() -> list[str]:
        kinds: list[str] = []
        async for event in service.stream_chat(
            ALICE, conversation.id, "把发布顺序讲一遍", agent=_agent()
        ):
            kinds.append(event.kind)
        return kinds

    kinds = asyncio.run(run())

    assert kinds[0] == "user_appended"
    assert kinds[-1] == "assistant_appended"
    assert "agent_event" in kinds
    # 落库两条：用户那句 + 最终答复
    page = service.page(ALICE, conversation.id)
    assert [message.role for message in page.messages] == ["user", "assistant"]
    assert page.messages[1].text == "好的，我记住了"


def test_stream_chat_aborts_without_storing_a_half_answer() -> None:
    """agent 没给 final：只留用户消息 + aborted，不能把半截当结果。"""

    class _NoFinalAgent:
        async def astream(self, messages):
            yield AgentEvent(type=EventType.TEXT_DELTA, step=1, text="说了一半")

    service = _service()
    conversation = service.create(ALICE)

    async def run() -> list[str]:
        kinds: list[str] = []
        async for event in service.stream_chat(
            ALICE, conversation.id, "讲一遍", agent=_NoFinalAgent()
        ):
            kinds.append(event.kind)
            if event.kind == "aborted":
                assert "只留下用户消息" in event.reason
        return kinds

    kinds = asyncio.run(run())

    assert kinds == ["user_appended", "agent_event", "aborted"]
    page = service.page(ALICE, conversation.id)
    assert [message.role for message in page.messages] == ["user"]


def test_stream_chat_does_not_store_assistant_when_consumer_stops_early() -> None:
    """消费到一半就断开：assistant 不落库（半截答复会污染下一轮上下文）。"""
    service = _service()
    conversation = service.create(ALICE)

    async def run() -> None:
        stream = service.stream_chat(ALICE, conversation.id, "讲一遍", agent=_agent())
        async for event in stream:
            if event.kind == "user_appended":
                await stream.aclose()
                return

    asyncio.run(run())

    page = service.page(ALICE, conversation.id)
    assert [message.role for message in page.messages] == ["user"]


def test_stream_chat_rejects_empty_text_before_touching_the_store() -> None:
    service = _service()
    conversation = service.create(ALICE)

    async def run() -> None:
        async for _ in service.stream_chat(ALICE, conversation.id, "   ", agent=_agent()):
            pass

    with pytest.raises(ChatInvalidError, match="text 不能为空"):
        asyncio.run(run())
    assert service.page(ALICE, conversation.id).messages == ()


def test_stream_chat_refuses_a_foreign_conversation_before_appending() -> None:
    """越权要在追加之前就发现，否则会留下半截历史。"""
    service = _service()
    conversation = service.create(ALICE)

    async def run() -> None:
        async for _ in service.stream_chat(BOB, conversation.id, "插一句", agent=_agent()):
            pass

    with pytest.raises(ConversationNotFoundError):
        asyncio.run(run())
    assert service.page(ALICE, conversation.id).messages == ()


def test_history_window_takes_the_most_recent_messages() -> None:
    """长会话必须带**最近**那一窗：从头取一页等于让模型永远看不到刚说的话。"""
    service = _service()
    conversation = service.create(ALICE)
    total = HISTORY_WINDOW + 10
    for index in range(total):
        service.append(ALICE, conversation.id, Message.user(f"m{index}"))

    start = max(0, total - HISTORY_WINDOW)
    window = service.messages(ALICE, conversation.id, after_seq=start, limit=HISTORY_WINDOW)

    assert len(window) == HISTORY_WINDOW
    assert window[-1].text == f"m{total - 1}"
    assert window[0].text == f"m{total - HISTORY_WINDOW}"
