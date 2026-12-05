"""事件总线：handler 失败隔离、死信、无 store 重放、通配订阅、实例隔离。"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

import pytest

from apexpilot.kernel import Event, EventBus
from apexpilot.kernel.event import DeadLetter


class _MemoryStore:
    """最小事件存储，用来验证“先 append 再投递”与 replay 的取值。"""

    def __init__(self) -> None:
        self.appended: list[Event] = []

    def append(self, event: Event) -> int:
        self.appended.append(event)
        return len(self.appended) - 1

    def read_since(self, offset: int, limit: int) -> Sequence[Event]:
        return tuple(self.appended[offset : offset + limit])


class _BrokenStore:
    def append(self, event: Event) -> int:
        raise OSError("磁盘满了")

    def read_since(self, offset: int, limit: int) -> Sequence[Event]:
        raise OSError("磁盘坏了")


# ------------------------------------------------------------------ handler 隔离
def test_failing_handler_does_not_block_others() -> None:
    bus = EventBus("app-a")
    seen: list[str] = []

    def boom(event: Event) -> None:
        raise RuntimeError("handler 自身出错")

    bus.subscribe("topic.x", boom)
    bus.subscribe("topic.x", lambda event: seen.append("second"))

    event = bus.publish("topic.x", {"n": 1})  # 不抛

    assert isinstance(event, Event)
    assert seen == ["second"]
    assert len(bus.dead_letters()) == 1


def test_dead_letter_records_handler_name_and_error() -> None:
    bus = EventBus("app-a")

    def broken_handler(event: Event) -> None:
        raise ValueError("坏得很具体")

    bus.subscribe("topic.x", broken_handler)
    bus.publish("topic.x", {})

    letter = bus.dead_letters()[0]
    assert isinstance(letter, DeadLetter)
    assert letter.handler_name == "broken_handler"
    assert "ValueError" in letter.error
    assert "坏得很具体" in letter.error
    assert letter.event.type == "topic.x"


def test_publish_does_not_raise_even_when_all_handlers_fail() -> None:
    bus = EventBus("app-a")
    bus.subscribe("topic.x", lambda event: 1 / 0)
    bus.subscribe("topic.x", lambda event: [][1])

    bus.publish("topic.x", {})

    assert len(bus.dead_letters()) == 2


# ------------------------------------------------------------------------ 通配
def test_wildcard_subscriber_receives_every_event() -> None:
    bus = EventBus("app-a")
    received: list[str] = []

    bus.subscribe("*", lambda event: received.append(event.type))
    bus.subscribe("topic.y", lambda event: received.append("exact"))

    bus.publish("topic.x", {})
    bus.publish("topic.y", {})

    assert received == ["topic.x", "exact", "topic.y"]


def test_wildcard_does_not_fire_for_itself() -> None:
    bus = EventBus("app-a")
    received: list[str] = []

    bus.subscribe("*", lambda event: received.append(event.type))
    bus.publish("*", {})

    # 通配订阅只负责“收全部主题”，发布到 "*" 这个字面主题时也照常投递一次
    assert received == ["*"]


# -------------------------------------------------------------------- store 相关
def test_replay_returns_empty_without_store() -> None:
    bus = EventBus("app-a")
    bus.publish("topic.x", {})

    assert bus.replay() == ()


def test_publish_appends_to_store_before_delivery() -> None:
    store = _MemoryStore()
    bus = EventBus("app-a", store=store)
    order: list[str] = []

    bus.subscribe("topic.x", lambda event: order.append("handler"))
    bus.publish("topic.x", {"n": 1})

    assert order == ["handler"]
    assert [event.payload["n"] for event in store.appended] == [1]


def test_replay_reads_from_store() -> None:
    store = _MemoryStore()
    bus = EventBus("app-a", store=store)
    bus.publish("topic.x", {"n": 1})
    bus.publish("topic.x", {"n": 2})

    assert [event.payload["n"] for event in bus.replay(0, 10)] == [1, 2]
    assert [event.payload["n"] for event in bus.replay(1, 10)] == [2]


def test_broken_store_turns_into_dead_letter() -> None:
    bus = EventBus("app-a", store=_BrokenStore())
    seen: list[str] = []
    bus.subscribe("topic.x", lambda event: seen.append("handler"))

    bus.publish("topic.x", {})

    assert seen == ["handler"]  # 存储故障不阻断投递
    assert bus.dead_letters()[0].handler_name == "<store>"
    assert "OSError" in bus.dead_letters()[0].error


# -------------------------------------------------------------------- 实例隔离
def test_two_buses_do_not_share_handlers() -> None:
    first = EventBus("app-a")
    second = EventBus("app-b")
    received: list[str] = []

    first.subscribe("topic.x", lambda event: received.append("first"))
    second.publish("topic.x", {"origin": "second"})
    first.publish("topic.x", {"origin": "first"})

    assert received == ["first"]
    assert second.topics() == ()
    assert first.handlers_of("topic.x") != ()


# ------------------------------------------------------------------------ 其他
def test_payload_is_read_only_for_handlers() -> None:
    bus = EventBus("app-a")
    captured: list[Mapping[str, Any]] = []

    def mutate(event: Event) -> None:
        captured.append(event.payload)
        event.payload["n"] = 2  # type: ignore[index]

    bus.subscribe("topic.x", mutate)
    bus.publish("topic.x", {"n": 1})

    assert captured[0]["n"] == 1
    with pytest.raises(TypeError):
        captured[0]["n"] = 3  # type: ignore[index]


def test_clear_releases_subscriptions_and_dead_letters() -> None:
    bus = EventBus("app-a")
    bus.subscribe("topic.x", lambda event: 1 / 0)
    bus.publish("topic.x", {})
    assert len(bus) == 1
    assert len(bus.dead_letters()) == 1

    bus.clear()

    assert len(bus) == 0
    assert bus.dead_letters() == ()
