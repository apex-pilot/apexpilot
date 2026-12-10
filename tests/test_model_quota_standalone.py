"""准入与结算可以脱离网关单独使用。

宿主自己的调用路径常常带逐跳补救（压缩上下文、摘图、剥离思考内容），此时不能把整条
调用交给 ``ModelGateway``；但「调用前查额度、调用后记账」这两条规则不该因此各写一份。
这里验证的就是这份单独可用的形态，以及 ``subject`` 这个口子。
"""

from __future__ import annotations

import pytest

from apexpilot.agentkit.model import Usage
from apexpilot.gateway.model import (
    MemoryQuotaLedger,
    QuotaExceededError,
    QuotaLimit,
    StaticQuotaPolicy,
    check_quota,
    grant_with,
    record_usage,
)
from apexpilot.kernel.policy import Principal


class Clock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def alice() -> Principal:
    return Principal(subject_id="alice", tenant_id="acme")


def test_没配策略或账本时既不拦也不记() -> None:
    usage = Usage(input_tokens=10, output_tokens=5)
    check_quota(None, None, alice(), now=1_000.0)
    record_usage(None, None, alice(), usage, now=1_000.0)


def test_超限时抛出带口径信息的错误() -> None:
    policy = StaticQuotaPolicy(grant_with(QuotaLimit("daily", 10, window_seconds=3_600)))
    ledger = MemoryQuotaLedger()
    clock = Clock()
    record_usage(policy, ledger, alice(), Usage(input_tokens=10, output_tokens=5), now=clock())

    with pytest.raises(QuotaExceededError) as info:
        check_quota(policy, ledger, alice(), now=clock())

    assert info.value.code == "quota_exceeded"
    assert (info.value.used, info.value.limit_tokens) == (15, 10)
    assert info.value.retry_after == 3_600


def test_窗口到期后额度恢复() -> None:
    policy = StaticQuotaPolicy(grant_with(QuotaLimit("daily", 10, window_seconds=60)))
    ledger = MemoryQuotaLedger()
    clock = Clock()
    record_usage(policy, ledger, alice(), Usage(input_tokens=10, output_tokens=5), now=clock())
    clock.advance(61)

    check_quota(policy, ledger, alice(), now=clock())  # 不抛即为恢复


def test_零用量不进账本() -> None:
    """供应商没给 usage 时记 0 只是噪音，还会把桶填满挤掉有用的记录。"""
    policy = StaticQuotaPolicy(grant_with(QuotaLimit("daily", 1)))
    ledger = MemoryQuotaLedger()
    record_usage(policy, ledger, alice(), Usage(), now=1_000.0)

    assert ledger.used("alice", QuotaLimit("daily", 1, window_seconds=86_400), 1_000.0) == 0


def test_subject_可以记在租户头上而身份仍是用户() -> None:
    """账本键与身份解耦：判定和结算都用同一个键，scope / 审计里的主体不受影响。"""
    policy = StaticQuotaPolicy(grant_with(QuotaLimit("tenant_daily", 10, window_seconds=3_600)))
    ledger = MemoryQuotaLedger()

    record_usage(
        policy,
        ledger,
        alice(),
        Usage(input_tokens=10, output_tokens=5),
        now=1_000.0,
        subject="acme",
    )

    with pytest.raises(QuotaExceededError):
        check_quota(policy, ledger, alice(), now=1_000.0, subject="acme")

    # 用户自己的桶没被动过：换回默认键就还能用
    assert ledger.used("alice", QuotaLimit("tenant_daily", 10, window_seconds=3_600), 1_000.0) == 0
    assert alice().subject_id == "alice"
