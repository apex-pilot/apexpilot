"""会话账本的异步协议与实现。

重点不是「能不能 await」，而是三件事：

- 语义必须与同步版逐条一致（同一批操作，两套 store 得到同样的结果）——否则宿主从
  ``ChatStore`` 换到 ``AsyncChatStore`` 会悄悄改变行为；
- 「只追加」这条约束不能被绕过：没有任何改/删消息的方法，两套都没有；
- 越权与不存在走同一条路（``get`` 返回 ``None``、``append``/``page`` 报「会话不存在」），
  不能让调用方从异常类型上分出「这个会话是别人的」。
"""

from __future__ import annotations

import pytest

from apexpilot.kernel import (
    AsyncChatStore,
    AsyncInMemoryChatStore,
    ChatInvalidError,
    ChatScope,
    ConversationNotFoundError,
    InMemoryChatStore,
)

SCOPE = ChatScope(tenant_id="t1", owner_id="u1")
OTHER = ChatScope(tenant_id="t1", owner_id="u2")


def test_satisfies_protocol():
    assert isinstance(AsyncInMemoryChatStore(), AsyncChatStore)


def test_no_update_or_delete_message_methods():
    """「只追加」是刻意的能力边界：历史才是证据，两张实现都不许偷偷提供改/删。"""
    for store in (AsyncInMemoryChatStore(), InMemoryChatStore()):
        for name in ("update_message", "delete_message", "edit", "remove"):
            assert not hasattr(store, name), (type(store).__name__, name)


async def test_create_and_get():
    store = AsyncInMemoryChatStore()
    created = await store.create(SCOPE, title="第一句")

    assert created.id
    assert created.title == "第一句"
    assert created.seq == 0

    got = await store.get(SCOPE, created.id)
    assert got == created


async def test_create_with_explicit_id_collision_raises():
    """撞 id 不许静默覆盖——覆盖等于把别人的历史抹掉。"""
    store = AsyncInMemoryChatStore()
    await store.create(SCOPE, conversation_id="conv-1")
    with pytest.raises(ChatInvalidError):
        await store.create(SCOPE, conversation_id="conv-1")


async def test_get_from_other_scope_is_none():
    """越权与不存在返回同一个结果：调用方无从区分「这个会话是别人的」。"""
    store = AsyncInMemoryChatStore()
    await store.create(SCOPE, conversation_id="conv-1")

    assert await store.get(OTHER, "conv-1") is None
    assert await store.get(SCOPE, "conv-不存在") is None


async def test_list_only_own_scope_and_respects_limit():
    store = AsyncInMemoryChatStore()
    for i in range(3):
        await store.create(SCOPE, title=f"mine-{i}")
    await store.create(OTHER, title="not-mine")

    listed = await store.list(SCOPE, limit=2)
    assert len(listed) == 2
    assert all(c.scope == SCOPE for c in listed)

    with pytest.raises(ChatInvalidError):
        await store.list(SCOPE, limit=0)


async def test_append_assigns_increasing_seq():
    store = AsyncInMemoryChatStore()
    await store.create(SCOPE, conversation_id="conv-1")

    first = await store.append(SCOPE, "conv-1", role="user", text="hi", payload={"a": 1})
    second = await store.append(
        SCOPE, "conv-1", role="assistant", text="hello", payload={"b": 2}
    )

    assert (first.seq, second.seq) == (1, 2)
    assert (await store.get(SCOPE, "conv-1")).seq == 2


async def test_append_copies_payload():
    """落库的 payload 不能被调用方之后改自己的 dict 影响。"""
    store = AsyncInMemoryChatStore()
    await store.create(SCOPE, conversation_id="conv-1")
    payload = {"blocks": [{"text": "原始"}]}

    saved = await store.append(SCOPE, "conv-1", role="user", text="hi", payload=payload)
    payload["blocks"][0]["text"] = "改过了"

    assert saved.payload["blocks"][0]["text"] == "原始"


async def test_append_rejects_unknown_role_and_bad_payload():
    store = AsyncInMemoryChatStore()
    await store.create(SCOPE, conversation_id="conv-1")

    with pytest.raises(ChatInvalidError):
        await store.append(SCOPE, "conv-1", role="robot", text="x", payload={})
    with pytest.raises(ChatInvalidError):
        await store.append(SCOPE, "conv-1", role="user", text="x", payload="不是映射")


async def test_append_to_other_scope_raises_not_found():
    """往别人会话里追加是最需要拦住的越权，且报「会话不存在」而非「无权限」。"""
    store = AsyncInMemoryChatStore()
    await store.create(SCOPE, conversation_id="conv-1")

    with pytest.raises(ConversationNotFoundError):
        await store.append(OTHER, "conv-1", role="user", text="x", payload={})


async def test_page_uses_seq_cursor():
    store = AsyncInMemoryChatStore()
    await store.create(SCOPE, conversation_id="conv-1")
    for i in range(5):
        await store.append(SCOPE, "conv-1", role="user", text=f"m{i}", payload={})

    first = await store.page(SCOPE, "conv-1", after_seq=0, limit=2)
    assert [m.seq for m in first] == [1, 2]

    # 游标由上一页最后一条的 seq 给出，续读不重不漏
    second = await store.page(SCOPE, "conv-1", after_seq=first[-1].seq, limit=2)
    assert [m.seq for m in second] == [3, 4]

    with pytest.raises(ChatInvalidError):
        await store.page(SCOPE, "conv-1", after_seq=-1)
    with pytest.raises(ChatInvalidError):
        await store.page(SCOPE, "conv-1", limit=10_000)


async def test_page_from_other_scope_raises_not_found():
    store = AsyncInMemoryChatStore()
    await store.create(SCOPE, conversation_id="conv-1")

    with pytest.raises(ConversationNotFoundError):
        await store.page(OTHER, "conv-1")


# ── 与同步版逐条对照 ────────────────────────────────────────────────────────

async def _run(store) -> dict:
    """同一批操作跑在两套 store 上；返回值只保留与实现无关的部分（时间戳不比）。"""
    conv = await store.create(SCOPE, conversation_id="conv-1", title="标题")
    await store.append(SCOPE, "conv-1", role="user", text="问题", payload={"n": 1})
    await store.append(SCOPE, "conv-1", role="assistant", text="回答", payload={"n": 2})
    listed = await store.list(SCOPE)
    page = await store.page(SCOPE, "conv-1", after_seq=1)
    return {
        "seq": (await store.get(SCOPE, "conv-1")).seq,
        "created_title": conv.title,
        "list_titles": sorted(c.title for c in listed),
        "page": [(m.seq, m.role, m.text, dict(m.payload)) for m in page],
    }


def _run_sync(store) -> dict:
    """同步版跑同一批操作（对照用，步骤与 `_run` 逐行对应）。"""
    conv = store.create(SCOPE, conversation_id="conv-1", title="标题")
    store.append(SCOPE, "conv-1", role="user", text="问题", payload={"n": 1})
    store.append(SCOPE, "conv-1", role="assistant", text="回答", payload={"n": 2})
    listed = store.list(SCOPE)
    page = store.page(SCOPE, "conv-1", after_seq=1)
    return {
        "seq": store.get(SCOPE, "conv-1").seq,
        "created_title": conv.title,
        "list_titles": sorted(c.title for c in listed),
        "page": [(m.seq, m.role, m.text, dict(m.payload)) for m in page],
    }


async def test_semantics_match_sync_store():
    """同一批操作，两套 store 的结果必须一致——否则换实现就是悄悄改行为。"""
    assert await _run(AsyncInMemoryChatStore()) == _run_sync(InMemoryChatStore())
