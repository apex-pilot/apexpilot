"""审计事件契约（Q-25）。

SDK 出**契约**，宿主出**存储**：

- :class:`AuditEvent` 是稳定字段集合，字段一旦发布不改名（改名等于改读者的查询语句）。
- :class:`AuditSink` 只有一个方法 ``write(event)``。落库、保留期、导出全部由宿主实现
  （SDK 不拥有数据，见 ``non-goals.data-export``）。
- 写入失败只累加 :attr:`AuditTrail.dropped`，**绝不影响业务**——与 ``kernel/metering`` 同一语义。

两条硬规则（都写进了测试）：

1. **不记录敏感内容**：token / 密钥 / 密码 / 消息正文一律不进事件。审计系统自己不能成为泄漏源。
2. **十个必发触发点**（:data:`REQUIRED_ACTIONS`）一个都不能漏：漏一个就等于合规链条断一处。
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Protocol, runtime_checkable

from .errors import ApexPilotError

__all__ = (
    "AuditContractError",
    "Actor",
    "ResourceRef",
    "AuditEvent",
    "AuditSink",
    "NullAuditSink",
    "LoggingAuditSink",
    "AuditTrail",
    "REQUIRED_ACTIONS",
    "scrub_extra",
    "OUTCOME_ALLOW",
    "OUTCOME_DENY",
    "OUTCOME_ERROR",
)

class AuditContractError(ApexPilotError, ValueError):
    """审计事件不合契约（action 不在清单、outcome 不在闭集）。

    单独成类而不是裸 ``ValueError``：宿主与 HTTP 层要把「传错了」映射成 400，
    而 ``except ValueError`` 会把代码里的其它 ValueError 一起吞掉。
    """

    code = "audit_contract_invalid"


OUTCOME_ALLOW = "allow"
OUTCOME_DENY = "deny"
OUTCOME_ERROR = "error"

#: 十个必发触发点。值是可对外的稳定英文码（不是日志文案，也不是 i18n key）。
REQUIRED_ACTIONS: Mapping[str, str] = {
    "auth.failed": "鉴权失败（缺 / 坏 / 过期 token）",
    "authz.denied": "权限拒绝（scope 或 RBAC capability）",
    "ratelimit.triggered": "限流触发",
    "plugin.load": "插件装载 / 拒载",
    "sandbox.exec": "沙箱执行 / 拒绝",
    "approval.decide": "审批决定",
    "run.cancel": "执行取消",
    "config.change": "配置变更",
    "data.delete": "数据删除",
    "credential.use": "凭证使用",
}

#: 敏感字段名（小写子串匹配）。命中即丢弃，不写事件。
_SENSITIVE_KEYS = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "credential",
    "private_key",
    "signature",
)

_MAX_EXTRA_VALUE = 512


def scrub_extra(extra: Mapping[str, Any]) -> dict[str, str]:
    """清洗 ``extra``：丢敏感键、压平标量、截断过长值。

    敏感键是**丢**不是脱敏——"打码后的 token 前六位"仍然不该出现在审计里。
    需要引用凭证时传 ``credential_id``（以 ``_id`` 结尾的引用键会被保留）。
    """
    out: dict[str, str] = {}
    for raw_key, raw_value in extra.items():
        key = str(raw_key)
        lowered = key.lower()
        # 以 id 结尾的是**引用**（credential_id / key_id），引用可以记，值不行
        is_reference = lowered.endswith(("_id", ".id", "-id"))
        if not is_reference and any(marker in lowered for marker in _SENSITIVE_KEYS):
            continue
        text = raw_value if isinstance(raw_value, str) else str(raw_value)
        out[key] = text[:_MAX_EXTRA_VALUE]
    return out


@dataclass(frozen=True)
class Actor:
    """谁。``kind`` 区分人 / 系统 / 匿名，便于筛掉机器流量。"""

    subject_id: str
    tenant_id: Optional[str] = None
    kind: str = "user"

    def __post_init__(self) -> None:
        if not self.subject_id:
            raise ValueError("Actor.subject_id 不能为空：审计事件必须能定位到执行者")


@dataclass(frozen=True)
class ResourceRef:
    """对什么。只放类型与 id，**不放正文**。"""

    type: str
    id: str = ""

    def __post_init__(self) -> None:
        if not self.type:
            raise ValueError("ResourceRef.type 不能为空")


@dataclass(frozen=True)
class AuditEvent:
    """一条审计事件。字段顺序即契约顺序，宿主表结构照它建即可。"""

    action: str
    actor: Actor
    resource: ResourceRef
    outcome: str = OUTCOME_ALLOW
    reason_code: str = ""
    trace_id: str = ""
    ts: float = field(default_factory=time.time)
    extra: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.action not in REQUIRED_ACTIONS:
            # 不禁止自定义 action，但内部调用点必须落在清单内；自定义要走 audit.custom.* 前缀，
            # 否则"新增一个触发点"会悄悄绕过清单。
            if not self.action.startswith("audit.custom."):
                raise AuditContractError(
                    f"未知审计 action {self.action!r}：内置触发点见 REQUIRED_ACTIONS；"
                    "自定义请用 audit.custom.<name> 前缀"
                )
        if self.outcome not in (OUTCOME_ALLOW, OUTCOME_DENY, OUTCOME_ERROR):
            raise AuditContractError(f"outcome 必须是 allow/deny/error，当前 {self.outcome!r}")

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "actor": {
                "subject_id": self.actor.subject_id,
                "tenant_id": self.actor.tenant_id,
                "kind": self.actor.kind,
            },
            "resource": {"type": self.resource.type, "id": self.resource.id},
            "outcome": self.outcome,
            "reason_code": self.reason_code,
            "trace_id": self.trace_id,
            "ts": self.ts,
            "extra": dict(self.extra),
        }


@runtime_checkable
class AuditSink(Protocol):
    """落点。宿主实现写自己的表；SDK 不提供 SQL 实现（表结构归宿主）。"""

    def write(self, event: AuditEvent) -> None: ...


class NullAuditSink:
    """什么都不做。测试与「明确不要审计」的嵌入式场景用（零序列化）。"""

    __slots__ = ()

    def write(self, event: AuditEvent) -> None:  # noqa: ARG002 - 协议要求
        return None


class LoggingAuditSink:
    """默认 sink：一条事件一行 JSON，写 ``apexpilot.audit`` logger。

    比逐字段拼字符串好在：宿主日志采集器可以直接按 JSON 解析建索引，
    换 sink 时字段不用重新对齐。
    """

    __slots__ = ("_logger",)

    def __init__(self, logger: Optional[logging.Logger] = None) -> None:
        self._logger = logger or logging.getLogger("apexpilot.audit")

    def write(self, event: AuditEvent) -> None:
        self._logger.info(json.dumps(event.as_dict(), ensure_ascii=False, default=str))


class AuditTrail:
    """事件发射器（实例级，无模块状态）。

    用法::

        trail = AuditTrail(LoggingAuditSink())
        trail.emit(
            "authz.denied",
            actor=Actor(principal.subject_id, principal.tenant_id),
            resource=ResourceRef("tool", "builtin.echo"),
            outcome=OUTCOME_DENY,
            reason_code="insufficient_capability",
            trace_id=trace_id,
        )
    """

    __slots__ = ("_sink", "_clock", "_dropped", "_recent", "_keep")

    def __init__(
        self,
        sink: Optional[AuditSink] = None,
        *,
        clock: Callable[[], float] = time.time,
        keep: int = 50,
    ) -> None:
        if keep < 0:
            raise ValueError("keep 不能为负")
        # 不用 ``sink or NullAuditSink()``：宿主 sink 若定义了 __len__ 且为 0，
        # 会被当成假值静默换掉（与 cache 里同一个坑）。
        self._sink: AuditSink = sink if sink is not None else NullAuditSink()
        self._clock = clock
        self._dropped = 0
        self._recent: list[AuditEvent] = []
        self._keep = keep

    # ------------------------------------------------------------------ 属性
    @property
    def sink(self) -> AuditSink:
        return self._sink

    def set_sink(self, sink: Optional[AuditSink]) -> None:
        self._sink = sink if sink is not None else NullAuditSink()

    @property
    def dropped(self) -> int:
        """sink 抛异常丢掉的事件数（``apex doctor`` 读它）。"""
        return self._dropped

    def recent(self) -> tuple[AuditEvent, ...]:
        """最近 ``keep`` 条（试验台面板用；生产查询请查宿主自己的表）。"""
        return tuple(self._recent)

    # ------------------------------------------------------------------ 发射
    def emit(
        self,
        action: str,
        *,
        actor: Actor,
        resource: ResourceRef,
        outcome: str = OUTCOME_ALLOW,
        reason_code: str = "",
        trace_id: str = "",
        extra: Optional[Mapping[str, Any]] = None,
    ) -> AuditEvent:
        """构造并写出事件。**一定返回事件**，即使 sink 失败（调用方可能要拿它断言）。"""
        event = AuditEvent(
            action=action,
            actor=actor,
            resource=resource,
            outcome=outcome,
            reason_code=reason_code,
            trace_id=trace_id,
            ts=self._clock(),
            extra=scrub_extra(extra or {}),
        )
        if self._keep:
            self._recent.append(event)
            if len(self._recent) > self._keep:
                del self._recent[0]
        try:
            self._sink.write(event)
        except Exception:  # noqa: BLE001 - 旁路写入失败绝不拖垮业务
            self._dropped += 1
        return event
