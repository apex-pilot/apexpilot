"""连接器：去重（幂等）、熔断三态、凭证注入、错误代号。

三块各守一件事：

- **去重**守「同一条消息不处理两遍」——Webhook 重试是常态，重复处理的故障看起来
  像「用户说了两次」，极难定位；
- **熔断**守「对方挂了别再打」——重点是三态转换里的两个细节：「连续不是累计」和
  「半开只放一个」；
- **错误分类**守「配置错误抛、运行时故障返回结果」——两类混在一起，排障方向就错了。

时间一律注入 clock，不靠 sleep 撞运气；需要真并发的两处用 Barrier 对齐。
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any, Mapping

import pytest

from apexpilot.modules.connector import (
    CLOSED,
    HALF_OPEN,
    OPEN,
    CircuitBreaker,
    ConnectorService,
    DuplicateChannelError,
    EchoChannel,
    InboundMessage,
    InMemoryDedupe,
    InvalidMessageError,
    OutboundMessage,
    UnknownChannelError,
)
from apexpilot.modules.connector.errors import ConnectorError
from apexpilot.modules.connector.models import Attachment


def _inbound(external_id: str = "m-1", channel: str = "echo", **kwargs: Any) -> InboundMessage:
    return InboundMessage(
        channel=channel, external_id=external_id, sender="alice", text="你好", **kwargs
    )


class _Clock:
    """可推进的时钟。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _BrokenCredentials:
    """凭证 provider 抛错的版本。"""

    def headers_for(self, channel: str) -> Mapping[str, str]:
        raise RuntimeError("密钥已过期")


class _HeaderCredentials:
    def __init__(self, token: str = "t-1") -> None:
        self.token = token

    def headers_for(self, channel: str) -> Mapping[str, str]:
        return {"authorization": f"Bearer {self.token}"}


# ---------------------------------------------------------------- 去重


def test_first_delivery_is_accepted() -> None:
    """#1 首次投递被接受。"""
    service = ConnectorService()

    result = service.receive(_inbound())

    assert result.accepted is True
    assert result.duplicate is False
    assert result.key == "echo:m-1"
    assert result.first_seen_at is None


def test_second_delivery_is_duplicate_with_first_seen_at() -> None:
    """#2 同一 (channel, external_id) 第二次是重复，并给出首次时间。"""
    service = ConnectorService()
    service.receive(_inbound())

    result = service.receive(_inbound())

    assert result.accepted is False
    assert result.duplicate is True
    assert isinstance(result.first_seen_at, float)


def test_same_id_on_another_channel_is_not_duplicate() -> None:
    """#3 键含通道：两家通道各自生成的 id 很可能撞车，不能互相吞掉。"""
    service = ConnectorService( )

    first = service.receive(_inbound(channel="echo"))
    second = service.receive(_inbound(channel="im.feishu"))

    assert first.accepted is True
    assert second.accepted is True


def test_expired_key_counts_as_new() -> None:
    """#4 过 TTL 后同一 id 再来算新消息（平台复用序号时不能被永久吞掉）。"""
    clock = _Clock()
    dedupe = InMemoryDedupe(ttl=10.0, clock=clock)
    service = ConnectorService(dedupe=dedupe)

    assert service.receive(_inbound()).accepted is True
    clock.advance(11.0)
    again = service.receive(_inbound())

    assert again.accepted is True
    assert again.duplicate is False


def test_capacity_evicts_oldest() -> None:
    """#5 超容量淘汰最旧：去重表是内存结构，不设上限就是内存泄漏。"""
    clock = _Clock()
    dedupe = InMemoryDedupe(max_items=2, ttl=None, clock=clock)
    service = ConnectorService(dedupe=dedupe)

    service.receive(_inbound("m-1"))
    clock.advance(1.0)
    service.receive(_inbound("m-2"))
    clock.advance(1.0)
    service.receive(_inbound("m-3"))  # 此时 m-1 已被淘汰

    assert service.receive(_inbound("m-1")).accepted is True
    assert dedupe.size() == 2


@pytest.mark.parametrize(
    ("kwargs", "fragment"),
    [
        ({"channel": "  "}, "channel"),
        ({"external_id": ""}, "external_id"),
        ({"text": ""}, "attachments"),
    ],
)
def test_invalid_inbound_message_is_rejected(kwargs: dict[str, Any], fragment: str) -> None:
    """#6 缺通道 / 缺 external_id / 无内容 → 立刻拒，别让它进到去重表。"""
    payload: dict[str, Any] = {"channel": "echo", "external_id": "m-1", "text": "hi"}
    payload.update(kwargs)

    with pytest.raises(InvalidMessageError, match=fragment):
        InboundMessage(**payload)


def test_attachment_only_message_is_allowed() -> None:
    """图片消息没有文本，但有附件——不该被判空。"""
    message = InboundMessage(
        channel="echo",
        external_id="m-img",
        attachments=(Attachment(uri="https://example.com/a.png", mime="image/png"),),
    )

    assert message.text == ""
    assert len(message.attachments) == 1


def test_empty_outbound_message_is_rejected() -> None:
    """出站也拒空消息：发一条什么都没有的消息没有意义。"""
    with pytest.raises(InvalidMessageError, match="attachments"):
        OutboundMessage(text="   ")


# ---------------------------------------------------------------- 熔断


def test_consecutive_failures_open_the_circuit() -> None:
    """#7 连续失败到阈值 → open。"""
    clock = _Clock()
    breaker = CircuitBreaker(failure_threshold=3, open_seconds=30.0, clock=clock)

    for _ in range(2):
        breaker.record_failure("x")
    assert breaker.state("x") == CLOSED

    breaker.record_failure("x")
    assert breaker.state("x") == OPEN


def test_open_circuit_rejects_without_calling_channel() -> None:
    """#8 open 期间直接拒绝，通道调用次数不涨——请求根本没发出去。"""
    channel = EchoChannel("echo")
    channel.fail = True
    service = ConnectorService(circuit=CircuitBreaker(failure_threshold=1, open_seconds=30.0))
    service.register(channel)

    first = asyncio.run(service.deliver("echo", OutboundMessage(text="hi")))
    calls_after_first = channel.calls
    second = asyncio.run(service.deliver("echo", OutboundMessage(text="hi")))

    assert first.ok is False
    assert first.error_code == "channel_error"
    assert second.ok is False
    assert second.error_code == "circuit_open"
    assert second.attempts == 0
    assert second.circuit == "open"
    assert channel.calls == calls_after_first


def test_circuit_reports_half_open_after_timeout() -> None:
    """#9 open_seconds 到期后进入 half_open，并放行一个探针。"""
    clock = _Clock()
    breaker = CircuitBreaker(failure_threshold=1, open_seconds=5.0, clock=clock)
    breaker.record_failure("x")
    assert breaker.state("x") == OPEN

    clock.advance(5.0)

    assert breaker.state("x") == HALF_OPEN
    assert breaker.allow("x") is True


def test_half_open_success_closes_and_clears() -> None:
    """#10 探针成功 → closed 且计数清零。"""
    clock = _Clock()
    breaker = CircuitBreaker(failure_threshold=1, open_seconds=5.0, clock=clock)
    breaker.record_failure("x")
    clock.advance(5.0)

    assert breaker.allow("x") is True
    breaker.record_success("x")

    assert breaker.state("x") == CLOSED
    assert breaker.failures("x") == 0


def test_half_open_failure_reopens_and_restarts_timer() -> None:
    """#11 探针失败 → 回 open 并重新计时（不能沿用上次的打开时刻）。"""
    clock = _Clock()
    breaker = CircuitBreaker(failure_threshold=1, open_seconds=5.0, clock=clock)
    breaker.record_failure("x")
    clock.advance(5.0)
    assert breaker.allow("x") is True

    breaker.record_failure("x")
    assert breaker.state("x") == OPEN

    clock.advance(4.0)  # 距重新打开 4s，还没到 5s
    assert breaker.state("x") == OPEN
    clock.advance(1.0)
    assert breaker.state("x") == HALF_OPEN


def test_success_resets_the_failure_count() -> None:
    """#12 「连续」不是「累计」：中间成功一次就清零。"""
    breaker = CircuitBreaker(failure_threshold=3, open_seconds=30.0)

    breaker.record_failure("x")
    breaker.record_failure("x")
    breaker.record_success("x")
    breaker.record_failure("x")
    breaker.record_failure("x")

    assert breaker.state("x") == CLOSED
    assert breaker.failures("x") == 2


def test_circuits_are_isolated_per_channel() -> None:
    """#13 按通道分键：A 熔断不影响 B。"""
    breaker = CircuitBreaker(failure_threshold=1, open_seconds=30.0)

    breaker.record_failure("a")

    assert breaker.state("a") == OPEN
    assert breaker.state("b") == CLOSED
    assert breaker.allow("b") is True


def test_half_open_only_lets_one_probe_through() -> None:
    """#14 半开只放一个：放开全部等于没熔断，对方刚挂过会被再打死一次。"""
    clock = _Clock()
    breaker = CircuitBreaker(failure_threshold=1, open_seconds=5.0, clock=clock)
    breaker.record_failure("x")
    clock.advance(5.0)

    barrier = threading.Barrier(2)
    results: list[bool] = []
    lock = threading.Lock()

    def _probe() -> None:
        barrier.wait(timeout=5)
        allowed = breaker.allow("x")
        with lock:
            results.append(allowed)

    threads = [threading.Thread(target=_probe) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert sorted(results) == [False, True]


def test_breaker_rejects_invalid_config() -> None:
    with pytest.raises(ValueError, match="failure_threshold"):
        CircuitBreaker(failure_threshold=0)
    with pytest.raises(ValueError, match="open_seconds"):
        CircuitBreaker(open_seconds=0)


def test_breaker_reset() -> None:
    breaker = CircuitBreaker(failure_threshold=1, open_seconds=30.0)
    breaker.record_failure("x")

    breaker.reset("x")

    assert breaker.state("x") == CLOSED
    assert breaker.allow("x") is True


# ---------------------------------------------------------------- 出站


def test_deliver_returns_channel_id() -> None:
    """#15 正常投递返回通道侧 id。"""
    service = ConnectorService()
    service.register(EchoChannel("echo"))

    result = asyncio.run(service.deliver("echo", OutboundMessage(text="收到")))

    assert result.ok is True
    assert result.external_id == "echo-1"
    assert result.attempts == 1
    assert result.error_code is None


def test_channel_exception_becomes_channel_error() -> None:
    """#16 通道抛错 → channel_error，原文保留（代号分类，原文排障）。"""
    channel = EchoChannel("echo")
    channel.fail = True
    service = ConnectorService()
    service.register(channel)

    result = asyncio.run(service.deliver("echo", OutboundMessage(text="hi")))

    assert result.ok is False
    assert result.error_code == "channel_error"
    assert "RuntimeError" in (result.error or "")
    assert "500" in (result.error or "")


def test_credential_failure_skips_channel() -> None:
    """#17 凭证 provider 抛错 → credential，且通道**没有被调用**。"""
    channel = EchoChannel("echo")
    service = ConnectorService()
    service.register(channel, credentials=_BrokenCredentials())

    result = asyncio.run(service.deliver("echo", OutboundMessage(text="hi")))

    assert result.ok is False
    assert result.error_code == "credential"
    assert result.attempts == 0
    assert channel.calls == 0


def test_credential_headers_reach_the_channel() -> None:
    """凭证不是摆设：headers 必须真的传到通道。"""
    channel = EchoChannel("echo")
    service = ConnectorService()
    service.register(channel, credentials=_HeaderCredentials("secret-1"))

    asyncio.run(service.deliver("echo", OutboundMessage(text="hi")))

    _, headers = channel.sent[0]
    assert headers == {"authorization": "Bearer secret-1"}


def test_unknown_channel_raises_not_returns_failure() -> None:
    """#18 通道名拼错是开发期错误，必须抛；返回 ok=False 会被当成「对方挂了」。"""
    service = ConnectorService()

    with pytest.raises(UnknownChannelError, match="未注册"):
        asyncio.run(service.deliver("nope", OutboundMessage(text="hi")))


def test_duplicate_channel_registration_is_rejected() -> None:
    service = ConnectorService()
    service.register(EchoChannel("echo"))

    with pytest.raises(DuplicateChannelError, match="已经注册过"):
        service.register(EchoChannel("echo"))


def test_channel_without_name_is_rejected() -> None:
    class _Nameless:
        async def send(self, message: Any, *, headers: Mapping[str, str]) -> str | None:
            return None

    with pytest.raises(ConnectorError, match="name"):
        ConnectorService().register(_Nameless())


def test_circuit_open_result_shape() -> None:
    """#19 熔断打开时 attempts=0 且 circuit 明确，调用方能据此区分「没发」和「发失败」。"""
    channel = EchoChannel("echo")
    channel.fail = True
    service = ConnectorService(circuit=CircuitBreaker(failure_threshold=1, open_seconds=60.0))
    service.register(channel)

    asyncio.run(service.deliver("echo", OutboundMessage(text="hi")))
    result = asyncio.run(service.deliver("echo", OutboundMessage(text="hi")))

    assert result.circuit == "open"
    assert result.attempts == 0
    assert "熔断" in (result.error or "")


# ---------------------------------------------------------------- 观测


def test_stats_reports_every_channel() -> None:
    """#20 每通道的 sent / failed / rejected / circuit 都可读。"""
    ok_channel = EchoChannel("ok")
    bad_channel = EchoChannel("bad")
    bad_channel.fail = True
    service = ConnectorService(circuit=CircuitBreaker(failure_threshold=5, open_seconds=60.0))
    service.register(ok_channel)
    service.register(bad_channel)

    asyncio.run(service.deliver("ok", OutboundMessage(text="hi")))
    asyncio.run(service.deliver("bad", OutboundMessage(text="hi")))
    stats = service.stats()

    assert stats is not None
    by_name = {item["name"]: item for item in stats["channels"]}
    assert by_name["ok"]["sent"] == 1
    assert by_name["ok"]["circuit"] == CLOSED
    assert by_name["bad"]["failed"] == 1
    assert by_name["bad"]["circuit"] == CLOSED  # 阈值 5，还没到
    assert stats["inbound"] == {"accepted": 0, "duplicate": 0}


def test_stats_single_channel_and_unknown() -> None:
    """#21 单通道视图；未注册的通道返回 None（而不是编一个空统计）。"""
    service = ConnectorService()
    service.register(EchoChannel("echo"))
    service.receive(_inbound())

    single = service.stats("echo")
    assert single is not None
    assert single["name"] == "echo"
    assert service.stats()["inbound"] == {"accepted": 1, "duplicate": 0}

    assert service.stats("nope") is None


def test_raw_is_read_only() -> None:
    """#22 raw 是只读视图：可变 raw 等于让先跑的处理器改掉后跑处理器看到的。"""
    message = InboundMessage(
        channel="echo", external_id="m-1", text="hi", raw={"chat_type": "group"}
    )

    with pytest.raises(TypeError):
        message.raw["chat_type"] = "private"  # type: ignore[index]


def test_raw_is_copied_not_shared() -> None:
    """外部 dict 后续被改，不该影响消息里已经冻结的那份。"""
    payload = {"k": 1}
    message = InboundMessage(channel="echo", external_id="m-1", text="hi", raw=payload)

    payload["k"] = 2

    assert message.raw["k"] == 1
