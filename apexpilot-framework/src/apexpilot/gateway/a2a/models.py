"""A2A 协议核心：能力声明 + 消息 + 任务 + 状态机。

这一层不知道传输怎么走，也不知道任务怎么跑（那是 ``server`` 与宿主的 ``TaskExecutor``）。
纯数据 + 纯判定，所以能被任何传输复用。

**键名风格**：内部字段 snake_case（U-3 裁决），``to_dict()`` 输出 **camelCase**——
A2A 是对外协议，通用 A2A 客户端按 ``messageId`` / ``contextId`` 解析，输出 snake_case
会让所有现成客户端都接不上。分界线就在 ``to_dict``。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import StrEnum
from types import MappingProxyType
from typing import Any, ClassVar

from .errors import InvalidPartError, InvalidTransitionError, TaskTerminalError

__all__ = (
    "ALLOWED_TRANSITIONS",
    "TERMINAL_STATES",
    "AgentCard",
    "AgentSkill",
    "A2ARole",
    "Artifact",
    "DataPart",
    "FilePart",
    "Message",
    "Part",
    "Task",
    "TaskState",
    "TaskStatus",
    "TextPart",
    "advance",
    "parse_part",
    "push_message",
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _frozen(value: Mapping[str, Any] | None) -> Mapping[str, Any]:
    return MappingProxyType(dict(value or {}))


class TaskState(StrEnum):
    """任务状态。六个值，其中三个是终态。"""

    SUBMITTED = "submitted"
    WORKING = "working"
    INPUT_REQUIRED = "input-required"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"


#: 终态：到达之后不能再改（规格判断点 1）。
TERMINAL_STATES: frozenset[TaskState] = frozenset(
    {TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELED}
)

#: 允许的迁移（规格 §3）。表里没有的一律拒绝，不做「就近纠正」（判断点 2）。
#:
#: ``submitted → completed`` 是允许的：同步短任务不该被迫经过 ``working``，
#: 否则客户端会看到一个只闪一下的中间态。
ALLOWED_TRANSITIONS: Mapping[TaskState, frozenset[TaskState]] = MappingProxyType(
    {
        TaskState.SUBMITTED: frozenset(
            {TaskState.WORKING, TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELED}
        ),
        TaskState.WORKING: frozenset(
            {
                TaskState.INPUT_REQUIRED,
                TaskState.COMPLETED,
                TaskState.FAILED,
                TaskState.CANCELED,
            }
        ),
        TaskState.INPUT_REQUIRED: frozenset(
            {TaskState.WORKING, TaskState.FAILED, TaskState.CANCELED}
        ),
        TaskState.COMPLETED: frozenset(),
        TaskState.FAILED: frozenset(),
        TaskState.CANCELED: frozenset(),
    }
)


class A2ARole(StrEnum):
    """A2A 的两个角色。

    刻意不复用 ``agentkit.message.Role``：那里的 ``assistant`` 是给模型看的，
    这里是给**另一个智能体**看的。两套词汇混用，「agent 说的话被当成模型回复
    直接塞回上下文」这类错会很难查。
    """

    USER = "user"
    AGENT = "agent"


# ------------------------------------------------------------------------ Part
@dataclass(frozen=True)
class TextPart:
    """纯文本片段。"""

    kind: ClassVar[str] = "text"

    text: str
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.text, str) or not self.text.strip():
            raise InvalidPartError("TextPart.text 必须是非空字符串")
        object.__setattr__(self, "metadata", _frozen(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "text": self.text, "metadata": dict(self.metadata)}


@dataclass(frozen=True)
class FilePart:
    """文件片段。``uri`` 与 ``data`` 二选一——都空等于没说文件是什么。"""

    kind: ClassVar[str] = "file"

    name: str = ""
    mime_type: str = "application/octet-stream"
    uri: str | None = None
    data: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if bool(self.uri) == bool(self.data):
            raise InvalidPartError(
                "FilePart 必须且只能给 uri 或 data 之一（bytes 用 base64 字符串传）"
            )
        object.__setattr__(self, "metadata", _frozen(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        inner: dict[str, Any] = {"name": self.name, "mimeType": self.mime_type}
        if self.uri:
            inner["uri"] = self.uri
        if self.data:
            inner["bytes"] = self.data
        return {"kind": self.kind, "file": inner, "metadata": dict(self.metadata)}


@dataclass(frozen=True)
class DataPart:
    """结构化数据片段（JSON 对象）。"""

    kind: ClassVar[str] = "data"

    data: Mapping[str, Any] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.data, Mapping):
            raise InvalidPartError(f"DataPart.data 必须是映射，当前为 {type(self.data).__name__}")
        object.__setattr__(self, "data", _frozen(self.data))
        object.__setattr__(self, "metadata", _frozen(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "data": dict(self.data), "metadata": dict(self.metadata)}


Part = TextPart | FilePart | DataPart

#: kind → 构造器。**只认表里这三种**（判断点 5）：未知 kind 直接拒绝，
#: 不做「当纯文本处理」的猜测——猜错会把一段 JSON 当话喂给模型，而且没人知道为什么。
_PART_BUILDERS = {"text": TextPart, "file": FilePart, "data": DataPart}


def parse_part(raw: Mapping[str, Any]) -> Part:
    """把一条 part 的 dict 解析成三类之一。"""
    if not isinstance(raw, Mapping):
        raise InvalidPartError(f"part 必须是映射，当前为 {type(raw).__name__}")
    kind = str(raw.get("kind") or "").strip()
    if kind not in _PART_BUILDERS:
        raise InvalidPartError(
            f"未知的 part kind={kind!r}；只支持 text / file / data（不做类型猜测）"
        )
    if kind == "text":
        return TextPart(text=str(raw.get("text") or ""), metadata=raw.get("metadata") or {})
    if kind == "file":
        inner = raw.get("file")
        if not isinstance(inner, Mapping):
            raise InvalidPartError("file part 必须带 file 对象（含 uri 或 bytes）")
        return FilePart(
            name=str(inner.get("name") or ""),
            mime_type=str(inner.get("mimeType") or "application/octet-stream"),
            uri=inner.get("uri"),
            data=inner.get("bytes"),
            metadata=raw.get("metadata") or {},
        )
    return DataPart(data=raw.get("data") or {}, metadata=raw.get("metadata") or {})


# ------------------------------------------------------------------------ Message
@dataclass(frozen=True)
class Message:
    """一条 A2A 消息。``parts`` 不允许为空——空消息在协议里没有含义。"""

    role: A2ARole
    parts: tuple[Part, ...]
    message_id: str = ""
    task_id: str | None = None
    context_id: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.role, A2ARole):
            object.__setattr__(self, "role", A2ARole(self.role))
        object.__setattr__(self, "parts", tuple(self.parts))
        if not self.parts:
            raise InvalidPartError("Message.parts 不能为空：空消息在协议里没有含义")
        for item in self.parts:
            if not isinstance(item, (TextPart, FilePart, DataPart)):
                raise InvalidPartError(
                    f"parts 里只能是 TextPart/FilePart/DataPart，当前为 {type(item).__name__}"
                )
        object.__setattr__(self, "metadata", _frozen(self.metadata))

    @property
    def text(self) -> str:
        """把所有文本片段拼起来，方便宿主快速取「用户说了什么」。"""
        return "".join(item.text for item in self.parts if isinstance(item, TextPart))

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "role": self.role.value,
            "parts": [item.to_dict() for item in self.parts],
            "messageId": self.message_id,
            "metadata": dict(self.metadata),
        }
        if self.task_id:
            payload["taskId"] = self.task_id
        if self.context_id:
            payload["contextId"] = self.context_id
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Message:
        if not isinstance(raw, Mapping):
            raise InvalidPartError(f"message 必须是映射，当前为 {type(raw).__name__}")
        parts_raw = raw.get("parts")
        if not isinstance(parts_raw, Sequence) or isinstance(parts_raw, (str, bytes)):
            raise InvalidPartError("message.parts 必须是数组")
        return cls(
            role=A2ARole(str(raw.get("role") or "")),
            parts=tuple(parse_part(item) for item in parts_raw),
            message_id=str(raw.get("messageId") or ""),
            task_id=raw.get("taskId"),
            context_id=raw.get("contextId"),
            metadata=raw.get("metadata") or {},
        )


@dataclass(frozen=True)
class Artifact:
    """任务产出。与 message 分开：artifact 是「结果」，message 是「对话」。"""

    name: str
    parts: tuple[Part, ...] = ()
    artifact_id: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise InvalidPartError("Artifact.name 必须是非空字符串")
        object.__setattr__(self, "parts", tuple(self.parts))

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "artifactId": self.artifact_id,
            "parts": [item.to_dict() for item in self.parts],
        }


# ------------------------------------------------------------------------ Task
@dataclass(frozen=True)
class TaskStatus:
    """状态 + 一条可选的快照消息。

    ``message`` 在 ``input-required`` 时**必填**（判断点 3）：没有向用户提问的消息，
    客户端知道要补输入却不知道该问什么，就是死锁。
    """

    state: TaskState
    message: Message | None = None
    timestamp: str = field(default_factory=_now)

    def __post_init__(self) -> None:
        if not isinstance(self.state, TaskState):
            object.__setattr__(self, "state", TaskState(self.state))
        if self.state is TaskState.INPUT_REQUIRED:
            if self.message is None:
                raise InvalidTransitionError(
                    "input-required 必须带一条 agent 消息：否则客户端知道要补输入，"
                    "却不知道该问用户什么"
                )
            if self.message.role is not A2ARole.AGENT:
                raise InvalidTransitionError(
                    f"input-required 的消息必须是 agent 角色，当前 role={self.message.role.value}"
                )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "state": self.state.value,
            "timestamp": self.timestamp,
        }
        if self.message is not None:
            payload["message"] = self.message.to_dict()
        return payload


@dataclass(frozen=True)
class Task:
    """一个任务。``history`` 是完整对话（含触发它的那条 user 消息）。"""

    id: str
    context_id: str
    status: TaskStatus
    history: tuple[Message, ...] = ()
    artifacts: tuple[Artifact, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("id", "context_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Task.{name} 必须是非空字符串，当前为 {value!r}")
        if not isinstance(self.status, TaskStatus):
            raise TypeError("status 必须是 TaskStatus")
        object.__setattr__(self, "history", tuple(self.history))
        object.__setattr__(self, "artifacts", tuple(self.artifacts))
        object.__setattr__(self, "metadata", _frozen(self.metadata))

    @property
    def state(self) -> TaskState:
        return self.status.state

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "contextId": self.context_id,
            "status": self.status.to_dict(),
            "history": [item.to_dict() for item in self.history],
            "artifacts": [item.to_dict() for item in self.artifacts],
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Task:
        """``to_dict()`` 的逆，持久化实现用它把库里的一行还原成任务。

        与 ``Message.from_dict`` 对称：有序列化就该有反序列化，否则每个宿主都要自己写
        一遍，而漏掉某层嵌套的后果很隐蔽——``TaskStatus`` 的 ``__post_init__`` 会兜住
        ``input-required`` 必须带消息这条，但 ``artifacts`` 或 ``metadata`` 丢了不会报错。
        """
        return cls(
            id=str(raw.get("id") or ""),
            context_id=str(raw.get("contextId") or ""),
            status=_status_from_dict(raw.get("status") or {}),
            history=tuple(Message.from_dict(item) for item in raw.get("history") or ()),
            artifacts=tuple(_artifact_from_dict(item) for item in raw.get("artifacts") or ()),
            metadata=raw.get("metadata") or {},
        )


def _artifact_from_dict(raw: Mapping[str, Any]) -> Artifact:
    return Artifact(
        name=str(raw.get("name") or ""),
        parts=tuple(parse_part(item) for item in raw.get("parts") or ()),
        artifact_id=str(raw.get("artifactId") or ""),
    )


def _status_from_dict(raw: Mapping[str, Any]) -> TaskStatus:
    message_raw = raw.get("message")
    return TaskStatus(
        state=TaskState(str(raw.get("state") or "")),
        message=Message.from_dict(message_raw) if isinstance(message_raw, Mapping) else None,
        timestamp=str(raw.get("timestamp") or _now()),
    )


def push_message(task: Task, message: Message) -> Task:
    """把一条消息并入 ``history``（不动状态）。

    单独一个函数而不是塞进 ``advance``：客户端补充消息时，状态可能已经在
    ``input-required`` 而下一步要转 ``working``——这两件事必须能分开做，
    否则就得写一个「只改 history」的重复分支。
    """
    if message.message_id and any(
        item.message_id and item.message_id == message.message_id for item in task.history
    ):
        return task
    return replace(task, history=(*task.history, message))


def advance(
    task: Task,
    state: TaskState,
    *,
    message: Message | None = None,
    artifacts: Sequence[Artifact] = (),
) -> Task:
    """把任务推进到 ``state``，返回**新**的 Task（不可变）。

    :raises TaskTerminalError: 当前已在终态
    :raises InvalidTransitionError: 迁移不在允许表里
    """
    if not isinstance(state, TaskState):
        state = TaskState(state)

    if task.is_terminal:
        raise TaskTerminalError(
            f"任务 {task.id} 已在终态 {task.state.value}，不能再改成 {state.value}"
            "（客户端拿到终态就停止轮询，之后再变会让它看到「完成的任务又动了」）"
        )

    allowed = ALLOWED_TRANSITIONS[task.state]
    if state not in allowed:
        raise InvalidTransitionError(
            f"任务 {task.id} 不能从 {task.state.value} 迁移到 {state.value}；"
            f"允许的目标是 {sorted(item.value for item in allowed) or '（终态，无目标）'}"
        )

    status = TaskStatus(state=state, message=message)
    updated = replace(task, status=status, artifacts=tuple(artifacts))
    return updated if message is None else push_message(updated, message)


# ------------------------------------------------------------------- AgentCard
@dataclass(frozen=True)
class AgentSkill:
    """一项能力。``id`` 全卡唯一（判断点 11）：客户端按它路由。"""

    id: str
    name: str
    description: str = ""
    tags: tuple[str, ...] = ()
    examples: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("id", "name"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"AgentSkill.{name} 必须是非空字符串，当前为 {value!r}")
        object.__setattr__(self, "tags", tuple(self.tags))
        object.__setattr__(self, "examples", tuple(self.examples))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "tags": list(self.tags),
            "examples": list(self.examples),
        }


@dataclass(frozen=True)
class AgentCard:
    """能力声明。**纯声明，不含运行时状态**（判断点 10）——它要能被缓存、写进静态文件、
    被索引服务抓取；塞进「当前几个任务」这类字段，缓存就永远失效。"""

    name: str
    description: str
    version: str
    url: str
    skills: tuple[AgentSkill, ...] = ()
    default_input_modes: tuple[str, ...] = ("text",)
    default_output_modes: tuple[str, ...] = ("text",)
    capabilities: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("name", "description", "version", "url"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"AgentCard.{name} 必须是非空字符串，当前为 {value!r}")
        object.__setattr__(self, "skills", tuple(self.skills))
        object.__setattr__(self, "default_input_modes", tuple(self.default_input_modes))
        object.__setattr__(self, "default_output_modes", tuple(self.default_output_modes))
        object.__setattr__(self, "capabilities", _frozen(self.capabilities))

        seen: set[str] = set()
        for skill in self.skills:
            if skill.id in seen:
                raise ValueError(
                    f"AgentCard.skills 里 id={skill.id!r} 重复；客户端按 skill id 路由，"
                    "重复会让结果取决于遍历顺序"
                )
            seen.add(skill.id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "url": self.url,
            "skills": [item.to_dict() for item in self.skills],
            "defaultInputModes": list(self.default_input_modes),
            "defaultOutputModes": list(self.default_output_modes),
            "capabilities": dict(self.capabilities),
        }
