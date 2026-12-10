"""消息模型：构造约束、多模态、带版本的序列化往返。"""

from __future__ import annotations

import pytest

from apexpilot.agentkit import (
    MESSAGE_SCHEMA_VERSION,
    BlockKind,
    ContentBlock,
    Message,
    MessageError,
    Role,
    ToolCall,
    UnsupportedMessageVersionError,
)


# ------------------------------------------------------------------ 便捷构造
def test_system_message_has_one_text_block() -> None:
    message = Message.system("你是助手")
    assert message.role is Role.SYSTEM
    assert message.text == "你是助手"
    assert len(message.content) == 1


def test_user_message_combines_text_and_blocks() -> None:
    image = ContentBlock.image("https://example.com/a.png", mime="image/png")
    message = Message.user("看这张", image)
    assert message.text == "看这张"
    assert [block.kind for block in message.content] == [BlockKind.TEXT, BlockKind.IMAGE]


def test_assistant_can_carry_text_and_tool_calls_together() -> None:
    call = ToolCall.new("builtin.web.search", {"q": "x"})
    message = Message.assistant("我先查一下", tool_calls=[call])
    assert message.text == "我先查一下"
    assert message.has_tool_calls()
    assert message.tool_calls[0].name == "builtin.web.search"


def test_assistant_can_have_empty_content() -> None:
    """纯工具调用的 assistant 消息没有文本，这是常态而不是异常。"""
    message = Message.assistant(tool_calls=[ToolCall.new("builtin.ping")])
    assert message.content == ()
    assert message.text == ""


def test_tool_calls_accept_raw_dicts_and_normalize_to_tool_call() -> None:
    """模型响应里的工具调用是 ``{"id","name","args"}`` 字典，构造期就转成 ToolCall。

    转换放在 ``__post_init__`` 而不是各调用点：下游读 ``call.name`` 与读
    ``call["name"]`` 不能同时成立，两边各自测试都能绿，只有真链路会崩。
    """
    message = Message.assistant(
        tool_calls=[{"id": "c1", "name": "builtin.web.search", "args": {"q": "x"}}]
    )
    call = message.tool_calls[0]
    assert isinstance(call, ToolCall)
    assert (call.id, call.name, dict(call.arguments)) == ("c1", "builtin.web.search", {"q": "x"})


def test_tool_calls_accept_arguments_key_as_well_as_args() -> None:
    """``arguments`` 是内部序列化的键名，``args`` 是协议里的叫法，两种都认。"""
    message = Message.assistant(
        tool_calls=[{"id": "c1", "name": "x.y", "arguments": {"a": 1}}]
    )
    assert dict(message.tool_calls[0].arguments) == {"a": 1}


def test_tool_call_dict_without_id_is_rejected_at_construction() -> None:
    """调用 id 是把结果对回调用的唯一凭据，缺失必须停在构造点。"""
    with pytest.raises(MessageError):
        Message.assistant(tool_calls=[{"name": "x.y", "args": {}}])


# -------------------------------------------------------------------- 构造约束
def test_tool_role_requires_tool_call_id() -> None:
    with pytest.raises(MessageError):
        Message(role=Role.TOOL, content=(ContentBlock.text_block("ok"),))


def test_tool_result_builds_valid_tool_message() -> None:
    message = Message.tool_result("call-1", "结果")
    assert message.role is Role.TOOL
    assert message.tool_call_id == "call-1"


def test_tool_calls_only_allowed_on_assistant() -> None:
    with pytest.raises(MessageError):
        Message(role=Role.USER, tool_calls=(ToolCall.new("builtin.ping"),))


def test_tool_call_id_only_allowed_on_tool_role() -> None:
    with pytest.raises(MessageError):
        Message(role=Role.USER, tool_call_id="call-1")


def test_unknown_role_is_rejected() -> None:
    with pytest.raises(ValueError):
        Message(role="robot")  # type: ignore[arg-type]


# ------------------------------------------------------------------ 内容块约束
def test_text_block_requires_text() -> None:
    with pytest.raises(MessageError):
        ContentBlock(kind=BlockKind.TEXT)


def test_image_block_requires_url() -> None:
    with pytest.raises(MessageError):
        ContentBlock(kind=BlockKind.IMAGE)


def test_json_block_rejects_malformed_text() -> None:
    with pytest.raises(MessageError):
        ContentBlock(kind=BlockKind.JSON, text="{不是 json")


def test_json_block_roundtrip() -> None:
    block = ContentBlock.json_block({"a": [1, 2], "名": "中文"})
    assert block.as_json() == {"a": [1, 2], "名": "中文"}


def test_as_json_rejects_non_json_block() -> None:
    with pytest.raises(MessageError):
        ContentBlock.text_block("x").as_json()


# ------------------------------------------------------------------ 不可变性
def test_message_is_immutable() -> None:
    message = Message.user("hi")
    with pytest.raises(Exception):
        message.role = Role.USER  # type: ignore[misc]


def test_meta_is_read_only_view() -> None:
    """外部传进来的 dict 被复制成只读视图，事后改原 dict 不能影响消息。"""
    source = {"trace_id": "t1"}
    message = Message.user("hi", meta=source)
    source["trace_id"] = "改了"
    assert message.meta["trace_id"] == "t1"
    with pytest.raises(TypeError):
        message.meta["x"] = "y"  # type: ignore[index]


# -------------------------------------------------------------------- 序列化
def test_roundtrip_keeps_multimodal_and_meta() -> None:
    original = Message.user(
        "带上图",
        ContentBlock.image("data:image/png;base64,AAA", mime="image/png"),
        ContentBlock.json_block({"k": 1}),
        name="tester",
        meta={"cache": True, "_vendor": {"detail": "high"}},
    )
    restored = Message.from_dict(original.to_dict())
    assert restored == original
    assert restored.meta["_vendor"] == {"detail": "high"}


def test_roundtrip_keeps_tool_calls() -> None:
    original = Message.assistant(
        tool_calls=[ToolCall(id="c1", name="mcp:browser.navigate", arguments={"url": "x"})]
    )
    restored = Message.from_dict(original.to_dict())
    assert restored == original


def test_serialized_form_is_json_safe() -> None:
    import json

    message = Message.user("hi", ContentBlock.image("https://e/a.png"))
    # 必须能被标准 json 直接序列化，否则存库/过消息队列都要额外编码
    assert json.loads(json.dumps(message.to_dict())) == message.to_dict()


def test_to_dict_carries_schema_version() -> None:
    assert Message.user("hi").to_dict()["v"] == MESSAGE_SCHEMA_VERSION


def test_unknown_version_is_rejected_not_guessed() -> None:
    data = Message.user("hi").to_dict()
    data["v"] = MESSAGE_SCHEMA_VERSION + 1
    with pytest.raises(UnsupportedMessageVersionError):
        Message.from_dict(data)


def test_from_dict_rejects_missing_role() -> None:
    with pytest.raises(MessageError):
        Message.from_dict({"v": MESSAGE_SCHEMA_VERSION, "content": []})


def test_from_dict_rejects_string_content() -> None:
    with pytest.raises(MessageError):
        Message.from_dict({"v": MESSAGE_SCHEMA_VERSION, "role": "user", "content": "hi"})


def test_from_dict_rejects_unknown_block_kind() -> None:
    with pytest.raises(MessageError):
        Message.from_dict(
            {
                "v": MESSAGE_SCHEMA_VERSION,
                "role": "user",
                "content": [{"kind": "hologram"}],
            }
        )


# ------------------------------------------------------------------ 可序列化
def test_messages_survive_pickle_round_trip() -> None:
    """消息要能进检查点、进程池、``copy.deepcopy``。

    ``meta`` / ``ContentBlock.meta`` / ``ToolCall.arguments`` 都是只读映射
    （``MappingProxyType``），那种对象本身**不可 pickle**——所以三个类都实现了
    ``__reduce__``。少了任何一个，整条消息都进不了持久化层，而报错信息
    （``cannot pickle 'mappingproxy' object``）离真正原因很远。
    """
    import copy
    import pickle

    messages = [
        Message.system("你是助手", meta={"inject": "project"}),
        Message.user("看图", ContentBlock.image("https://x/a.png")),
        Message.assistant(
            "我查一下",
            tool_calls=[{"id": "c1", "name": "x.y", "args": {"a": 1}}],
            meta={"reasoning_content": "想想"},
        ),
        Message.tool_result("c1", "结果", name="x.y", meta={"_task_complete": True}),
    ]

    assert pickle.loads(pickle.dumps(messages)) == messages
    assert copy.deepcopy(messages) == messages
    # 只读语义要在重建后保留，否则调用方能直接改历史消息
    with pytest.raises(TypeError):
        pickle.loads(pickle.dumps(messages))[0].meta["x"] = 1
