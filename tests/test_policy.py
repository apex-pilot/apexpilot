"""策略判定：无规则拒绝、任一拒绝即拒绝、规则异常拒绝、配额超限、实例独立。"""

from __future__ import annotations

import pytest

from apexpilot.kernel import Action, Decision, PolicyEngine, Principal


class _Allow:
    name = "allow"

    def evaluate(self, principal: Principal, action: Action) -> Decision:
        return Decision(allowed=True, reason="放行")


class _Deny:
    name = "deny"

    def __init__(self, reason: str = "命中拒绝规则") -> None:
        self.reason = reason

    def evaluate(self, principal: Principal, action: Action) -> Decision:
        return Decision(allowed=False, reason=self.reason, policy_name=self.name)


class _Explode:
    name = "explode"

    def evaluate(self, principal: Principal, action: Action) -> Decision:
        raise RuntimeError("规则自己写错了")


class _NoDecision:
    name = "sloppy"

    def evaluate(self, principal: Principal, action: Action):
        return True


def _principal(subject: str = "u1") -> Principal:
    return Principal(subject_id=subject, tenant_id="t1")


def _action() -> Action:
    return Action(resource="knowledge.doc", verb="read")


# ---------------------------------------------------------------------- 规则
def test_no_rule_denies_by_default() -> None:
    engine = PolicyEngine("app-a")

    decision = engine.evaluate(_principal(), _action())

    assert decision.allowed is False
    assert decision.reason == "无匹配策略"


def test_all_rules_must_pass() -> None:
    engine = PolicyEngine("app-a")
    engine.add_rule(_Allow())
    engine.add_rule(_Allow())

    decision = engine.evaluate(_principal(), _action())

    assert decision.allowed is True
    assert "allow" in decision.policy_name


def test_any_deny_rejects() -> None:
    engine = PolicyEngine("app-a")
    engine.add_rule(_Allow())
    engine.add_rule(_Deny("租户不匹配"))

    decision = engine.evaluate(_principal(), _action())

    assert decision.allowed is False
    assert decision.reason == "租户不匹配"
    assert decision.policy_name == "deny"


def test_rule_exception_is_treated_as_deny() -> None:
    engine = PolicyEngine("app-a")
    engine.add_rule(_Allow())
    engine.add_rule(_Explode())

    decision = engine.evaluate(_principal(), _action())

    assert decision.allowed is False
    assert "explode" in decision.reason
    assert "规则自己写错了" in decision.reason


def test_rule_returning_non_decision_is_rejected() -> None:
    engine = PolicyEngine("app-a")
    engine.add_rule(_NoDecision())

    decision = engine.evaluate(_principal(), _action())

    assert decision.allowed is False
    assert "sloppy" in decision.reason


def test_rule_without_evaluate_is_rejected() -> None:
    engine = PolicyEngine("app-a")

    with pytest.raises(TypeError):
        engine.add_rule(object())  # type: ignore[arg-type]


# ---------------------------------------------------------------------- 配额
def test_quota_rejects_when_exceeded() -> None:
    engine = PolicyEngine("app-a")
    engine.register_quota("llm.tokens", 10)

    assert engine.consume_quota("t1", "llm.tokens", 8).allowed is True
    decision = engine.consume_quota("t1", "llm.tokens", 5)

    assert decision.allowed is False
    assert "8" in decision.reason  # 已用
    assert "10" in decision.reason  # 上限
    assert engine.used_quota("t1", "llm.tokens") == 8


def test_quota_is_counted_per_tenant() -> None:
    engine = PolicyEngine("app-a")
    engine.register_quota("llm.tokens", 10)
    engine.consume_quota("t1", "llm.tokens", 10)

    assert engine.consume_quota("t1", "llm.tokens", 1).allowed is False
    assert engine.consume_quota("t2", "llm.tokens", 1).allowed is True


def test_unregistered_quota_is_unlimited() -> None:
    engine = PolicyEngine("app-a")

    decision = engine.consume_quota("t1", "unknown.resource", 1)

    assert decision.allowed is True
    assert "未登记配额" in decision.reason


def test_quota_counters_are_per_engine() -> None:
    first = PolicyEngine("app-a")
    second = PolicyEngine("app-b")
    first.register_quota("llm.tokens", 10)
    second.register_quota("llm.tokens", 10)

    first.consume_quota("t1", "llm.tokens", 9)

    assert first.used_quota("t1", "llm.tokens") == 9
    assert second.used_quota("t1", "llm.tokens") == 0
    assert second.consume_quota("t1", "llm.tokens", 9).allowed is True


def test_invalid_quota_arguments_are_rejected() -> None:
    engine = PolicyEngine("app-a")

    with pytest.raises(ValueError):
        engine.register_quota("llm.tokens", -1)
    with pytest.raises(ValueError):
        engine.consume_quota("t1", "llm.tokens", 0)
    with pytest.raises(ValueError):
        engine.consume_quota("", "llm.tokens", 1)


def test_rules_are_per_engine() -> None:
    first = PolicyEngine("app-a")
    second = PolicyEngine("app-b")
    first.add_rule(_Allow())

    assert first.evaluate(_principal(), _action()).allowed is True
    assert second.evaluate(_principal(), _action()).allowed is False


def test_principal_scopes_are_immutable_set() -> None:
    principal = Principal(subject_id="u1", scopes=frozenset({"read"}))

    assert principal.has_scope("read") is True
    assert principal.has_scope("write") is False
