"""``modules.app.bus``：注册、点对点投递、请求/应答、超时即 ``None``。"""

from __future__ import annotations

import asyncio

import pytest

from apexpilot.modules.app import AgentBus


async def test_register_and_deliver_envelope():
    bus = AgentBus()
    inbox = bus.register("writer", {"role": "write"})
    assert bus.is_registered("writer") is True
    assert bus.metadata_of("writer") == {"role": "write"}

    assert await bus.send("writer", {"type": "hi"}, from_agent="lead") is True
    envelope = await inbox.get()
    assert envelope["from"] == "lead"
    assert envelope["message"] == {"type": "hi"}
    assert isinstance(envelope["timestamp"], float)


async def test_send_to_unknown_returns_false():
    bus = AgentBus()
    assert await bus.send("nobody", {"a": 1}) is False
    assert await bus.receive("nobody") is None


async def test_request_reply_flow():
    bus = AgentBus()
    bus.register("asker")
    bus.register("expert")

    async def expert():
        question = await bus.receive("expert", timeout=1.0)
        await bus.reply(question["from"], {"content": "42", "from": "expert"})

    task = asyncio.create_task(expert())
    reply = await bus.ask("expert", "答案是什么？", from_agent="asker", timeout=1.0)
    await task
    assert reply == {"content": "42", "from": "expert"}


async def test_ask_offline_agent_returns_none_immediately():
    bus = AgentBus()
    bus.register("asker")
    assert await bus.ask("ghost", "hi", from_agent="asker", timeout=5.0) is None


async def test_receive_timeout_returns_none():
    bus = AgentBus()
    bus.register("a")
    assert await bus.receive("a", timeout=0.02) is None
    assert await bus.receive_reply("a", timeout=0.02) is None


async def test_replies_and_questions_use_separate_channels():
    """答复不会落到 inbox 里：否则接收方要自己「取出再放回」，并发下会丢消息。"""
    bus = AgentBus()
    inbox = bus.register("a")
    await bus.reply("a", {"content": "r"})
    assert inbox.empty() is True
    assert (await bus.receive_reply("a", timeout=0.05)) == {"content": "r"}


async def test_reregister_resets_channels():
    bus = AgentBus()
    old_inbox = bus.register("a")
    await bus.send("a", {"stale": True})
    new_inbox = bus.register("a")
    assert new_inbox is not old_inbox
    assert new_inbox.empty() is True  # 上一任的待办不带过来
    assert bus.registered() == ["a"]


def test_unregister_is_idempotent():
    bus = AgentBus()
    bus.register("a")
    bus.unregister("a")
    bus.unregister("a")
    assert bus.is_registered("a") is False
    assert bus.registered() == []


def test_register_rejects_blank_name():
    bus = AgentBus()
    with pytest.raises(ValueError):
        bus.register("")
    with pytest.raises(ValueError):
        bus.register("   ")


async def test_registered_keeps_registration_order():
    bus = AgentBus()
    for name in ("c", "a", "b"):
        bus.register(name)
    assert bus.registered() == ["c", "a", "b"]
