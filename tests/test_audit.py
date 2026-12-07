"""审计事件契约（Q-25）的守门测试。

三条硬性质：

* **十个必发触发点**在契约里，且自定义 action 必须带 ``audit.custom.`` 前缀（防悄悄新增触发点）；
* **sink 挂了不影响业务**，只累加 ``dropped``；
* **事件里检不出敏感内容**——审计系统不能自己变成泄漏源。
"""

from __future__ import annotations

import pytest

from apexpilot.kernel.audit import (
    OUTCOME_ALLOW,
    OUTCOME_DENY,
    REQUIRED_ACTIONS,
    Actor,
    AuditEvent,
    AuditTrail,
    LoggingAuditSink,
    NullAuditSink,
    ResourceRef,
    scrub_extra,
)


def _actor() -> Actor:
    return Actor("user-1", "tenant-a")


def _resource() -> ResourceRef:
    return ResourceRef("tool", "builtin.echo")


class _Recorder:
    """记录收到的事件。"""

    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def write(self, event: AuditEvent) -> None:
        self.events.append(event)


class _Broken:
    def __init__(self) -> None:
        self.calls = 0

    def write(self, event: AuditEvent) -> None:
        self.calls += 1
        raise RuntimeError("审计库抖了")


def test_required_actions_cover_the_ten_triggers() -> None:
    assert len(REQUIRED_ACTIONS) == 10
    # 名字是稳定英文码，不是中文文案（i18n 用它在宿主侧映射）
    assert "auth.failed" in REQUIRED_ACTIONS
    assert "run.cancel" in REQUIRED_ACTIONS
    assert all(action.isascii() for action in REQUIRED_ACTIONS)


def test_unknown_action_is_rejected_but_custom_prefix_is_allowed() -> None:
    with pytest.raises(ValueError):
        AuditEvent(action="whatever.happened", actor=_actor(), resource=_resource())

    event = AuditEvent(action="audit.custom.reconcile", actor=_actor(), resource=_resource())
    assert event.action == "audit.custom.reconcile"


def test_event_fields_are_complete_and_stable() -> None:
    trail = AuditTrail(_Recorder())
    event = trail.emit(
        "authz.denied",
        actor=_actor(),
        resource=_resource(),
        outcome=OUTCOME_DENY,
        reason_code="insufficient_capability",
        trace_id="trace-1",
        extra={"policy": "r3"},
    )

    payload = event.as_dict()
    assert payload["action"] == "authz.denied"
    assert payload["actor"] == {"subject_id": "user-1", "tenant_id": "tenant-a", "kind": "user"}
    assert payload["resource"] == {"type": "tool", "id": "builtin.echo"}
    assert payload["outcome"] == OUTCOME_DENY
    assert payload["reason_code"] == "insufficient_capability"
    assert payload["trace_id"] == "trace-1"
    assert payload["extra"] == {"policy": "r3"}
    assert payload["ts"] > 0


def test_sensitive_keys_are_dropped_not_masked() -> None:
    """打码不够——token 的任何片段都不该出现在审计里。"""
    cleaned = scrub_extra(
        {
            "access_token": "sk-live-abc",
            "Authorization": "Bearer xyz",
            "credential_id": "cred-9",
            "user_password": "hunter2",
            "route": "smart",
            "long": "x" * 600,
        }
    )
    assert "access_token" not in cleaned
    assert "Authorization" not in cleaned
    assert "user_password" not in cleaned
    assert cleaned["route"] == "smart"
    assert cleaned["credential_id"] == "cred-9"  # id 可以记，值不行
    assert len(cleaned["long"]) == 512


def test_sink_failure_never_breaks_the_caller() -> None:
    broken = _Broken()
    trail = AuditTrail(broken)

    event = trail.emit("ratelimit.triggered", actor=_actor(), resource=_resource())

    assert event.action == "ratelimit.triggered"  # 仍然返回事件
    assert broken.calls == 1
    assert trail.dropped == 1


def test_null_sink_is_silent_and_default() -> None:
    trail = AuditTrail()
    assert isinstance(trail.sink, NullAuditSink)
    trail.emit("plugin.load", actor=_actor(), resource=ResourceRef("plugin", "p1"))
    assert trail.dropped == 0


def test_recent_keeps_only_the_last_n() -> None:
    trail = AuditTrail(_Recorder(), keep=2)
    for index in range(5):
        trail.emit(
            "config.change",
            actor=_actor(),
            resource=ResourceRef("config", str(index)),
        )
    recent = trail.recent()
    assert len(recent) == 2
    assert [event.resource.id for event in recent] == ["3", "4"]


def test_actor_and_resource_reject_empty_identity() -> None:
    with pytest.raises(ValueError):
        Actor("")
    with pytest.raises(ValueError):
        ResourceRef("")


def test_outcome_is_a_closed_set() -> None:
    with pytest.raises(ValueError):
        AuditEvent(
            action="auth.failed",
            actor=_actor(),
            resource=_resource(),
            outcome="maybe",
        )


def test_logging_sink_writes_one_json_line(caplog: pytest.LogCaptureFixture) -> None:
    sink = LoggingAuditSink()
    trail = AuditTrail(sink)
    with caplog.at_level("INFO", logger="apexpilot.audit"):
        trail.emit("sandbox.exec", actor=_actor(), resource=ResourceRef("sandbox", "cli"))

    assert len(caplog.records) == 1
    body = caplog.records[0].getMessage()
    assert body.startswith("{") and '"action": "sandbox.exec"' in body


def test_allowed_outcome_defaults_to_allow() -> None:
    trail = AuditTrail(_Recorder())
    event = trail.emit("approval.decide", actor=_actor(), resource=ResourceRef("approval", "a1"))
    assert event.outcome == OUTCOME_ALLOW
