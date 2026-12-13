"""消息与多模态内容块：一轮对话里「到底传了什么」的唯一表示。

它只管**结构**，不管供应商差异：provider 的字段名映射是 :mod:`apexpilot.agentkit.model`
的事，token 计数与消息裁剪是记忆策略的事。

三条设计取舍：

- **对象不可变**：消息会在协程之间、重试之间反复共享，可变对象一旦被就地改动，
  出错点离原因很远。
- **序列化带版本号**：持久化过的消息（会话历史、checkpoint）会跨越版本，遇到不认识的
  版本必须报错而不是猜——猜错的后果是历史消息被静默解读成另一个意思。
- **``meta`` 原样透传**：供应商特有的字段（比如 cache 控制、多模态细节）不在本层解释，
  但也不允许在往返中丢掉。
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Optional

__all__ = (
    "MESSAGE_SCHEMA_VERSION",
    "Role",
    "BlockKind",
    "ContentBlock",
    "ToolCall",
    "Message",
    "MessageError",
    "UnsupportedMessageVersionError",
)

#: 序列化结构的版本号。结构发生不兼容变更时递增，并在 ``from_dict`` 里显式拒载旧版。
MESSAGE_SCHEMA_VERSION = 1


class MessageError(ValueError):
    """消息结构非法（角色与字段不匹配、块缺必需内容等）。"""


class UnsupportedMessageVersionError(MessageError):
    """反序列化时遇到不认识的版本号。"""


class Role(StrEnum):
    """消息角色。取值与主流聊天补全协议一致，便于适配层直接映射。"""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class BlockKind(StrEnum):
    """内容块的种类。"""

    TEXT = "text"
    IMAGE = "image"
    AUDIO = "audio"
    VIDEO = "video"
    FILE = "file"
    JSON = "json"


def _frozen(mapping: Optional[Mapping[str, Any]]) -> Mapping[str, Any]:
    """把外部传入的 dict 复制成只读视图，避免调用方事后改到消息内部。"""
    return MappingProxyType(dict(mapping or {}))


@dataclass(frozen=True)
class ContentBlock:
    """一段内容。类型由 :class:`BlockKind` 判别，不同种类要求不同的字段。

    ``text`` 与 ``url`` 都是 ``None`` 的块没有意义，构造时直接拒绝——让错误停在
    构造点，而不是留给下游某个适配器去猜该怎么办。
    """

    kind: BlockKind
    text: Optional[str] = None
    url: Optional[str] = None
    mime: Optional[str] = None
    meta: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", BlockKind(self.kind))
        object.__setattr__(self, "meta", _frozen(self.meta))

        if self.kind is BlockKind.TEXT:
            if self.text is None:
                raise MessageError("TEXT 块必须提供 text")
        elif self.kind is BlockKind.JSON:
            if self.text is None:
                raise MessageError("JSON 块必须提供 text（序列化后的 JSON 字符串）")
            try:
                json.loads(self.text)
            except (TypeError, ValueError) as exc:
                raise MessageError(f"JSON 块的 text 不是合法 JSON：{exc}") from exc
        else:
            # 媒体类块靠 url 定位内容；text 可作为说明文字一并带过来
            if self.url is None:
                raise MessageError(f"{self.kind.value} 块必须提供 url")

    def __reduce__(self):
        """支持 pickle / 深拷贝。

        ``meta`` 是 :class:`types.MappingProxyType`（只读视图），**它本身不可
        pickle**——不处理的话整条消息进不了任何持久化层（LangGraph 的检查点、
        进程池、``copy.deepcopy`` 都会抛 ``cannot pickle 'mappingproxy' object``）。
        这里转成普通 dict 交出去，重建时 ``__post_init__`` 会再包回只读视图。
        """
        return (
            _rebuild_content_block,
            (self.kind.value, self.text, self.url, self.mime, dict(self.meta)),
        )

    # ------------------------------------------------------------------ 便捷构造
    @classmethod
    def text_block(cls, text: str) -> ContentBlock:
        return cls(kind=BlockKind.TEXT, text=text)

    @classmethod
    def image(cls, url: str, *, mime: Optional[str] = None) -> ContentBlock:
        return cls(kind=BlockKind.IMAGE, url=url, mime=mime)

    @classmethod
    def audio(cls, url: str, *, mime: Optional[str] = None) -> ContentBlock:
        return cls(kind=BlockKind.AUDIO, url=url, mime=mime)

    @classmethod
    def video(cls, url: str, *, mime: Optional[str] = None) -> ContentBlock:
        return cls(kind=BlockKind.VIDEO, url=url, mime=mime)

    @classmethod
    def file(cls, url: str, *, mime: Optional[str] = None) -> ContentBlock:
        return cls(kind=BlockKind.FILE, url=url, mime=mime)

    @classmethod
    def json_block(cls, value: Any) -> ContentBlock:
        """把一个 Python 值序列化成 JSON 块（``ensure_ascii=False`` 保留中文）。"""
        return cls(kind=BlockKind.JSON, text=json.dumps(value, ensure_ascii=False))

    def as_json(self) -> Any:
        """JSON 块解析后的值；非 JSON 块调用即报错（不做隐式转换）。"""
        if self.kind is not BlockKind.JSON:
            raise MessageError(f"{self.kind.value} 块不是 JSON，不能按 JSON 解析")
        return json.loads(self.text or "null")

    # -------------------------------------------------------------------- 序列化
    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"kind": self.kind.value}
        if self.text is not None:
            data["text"] = self.text
        if self.url is not None:
            data["url"] = self.url
        if self.mime is not None:
            data["mime"] = self.mime
        if self.meta:
            data["meta"] = dict(self.meta)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ContentBlock:
        if not isinstance(data, Mapping):
            raise MessageError(f"内容块必须是映射，当前为 {type(data).__name__}")
        try:
            kind = BlockKind(data["kind"])
        except KeyError as exc:
            raise MessageError("内容块缺少 kind") from exc
        except ValueError as exc:
            raise MessageError(f"未知内容块种类：{data.get('kind')!r}") from exc
        return cls(
            kind=kind,
            text=data.get("text"),
            url=data.get("url"),
            mime=data.get("mime"),
            meta=data.get("meta") or {},
        )


@dataclass(frozen=True)
class ToolCall:
    """模型发起的一次工具调用。

    ``name`` 是带命名空间的工具 id（与注册表口径一致）；``arguments`` 是**已解析的**
    参数映射——解析 JSON 字符串是模型适配层的职责，到这里就必须是结构化的。
    """

    id: str
    name: str
    arguments: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise MessageError("工具调用 id 必须是非空字符串")
        if not isinstance(self.name, str) or not self.name.strip():
            raise MessageError("工具调用 name 必须是非空字符串")
        if not isinstance(self.arguments, Mapping):
            raise MessageError(
                f"工具调用 arguments 必须是映射，当前为 {type(self.arguments).__name__}"
            )
        object.__setattr__(self, "arguments", _frozen(self.arguments))

    @classmethod
    def new(cls, name: str, arguments: Optional[Mapping[str, Any]] = None) -> ToolCall:
        """模型没给调用 id 时用它生成——上层要靠 id 把结果对回调用。"""
        return cls(id=uuid.uuid4().hex, name=name, arguments=arguments or {})

    def __reduce__(self):
        """支持 pickle / 深拷贝（``arguments`` 是只读映射，不可直接 pickle）。"""
        return (_rebuild_tool_call, (self.id, self.name, dict(self.arguments)))

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "arguments": dict(self.arguments)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ToolCall:
        if not isinstance(data, Mapping):
            raise MessageError(f"工具调用必须是映射，当前为 {type(data).__name__}")
        return cls(
            id=data.get("id", ""),
            name=data.get("name", ""),
            arguments=data.get("arguments") or {},
        )


def _tool_call_of(raw: Any) -> ToolCall:
    """把外部传入的工具调用规范成 :class:`ToolCall`。

    接受 ``ToolCall`` 本身，也接受 ``{"id", "name", "args"}`` 这类映射——模型的原始
    响应就是那个形状，适配层与宿主代码里直接传字典很自然。**在构造期一次转完**，
    下游拿到的永远是 ``ToolCall``，不必每处再判「是对象还是字典」：那种判断一旦散在
    调用点上，每多一个入口就多一处漏判，漏判的表现是属性访问抛 ``TypeError`` 或
    下标访问抛 ``TypeError``，而且两边各自的测试都是绿的。

    ``args`` 与 ``arguments`` 两种键名都认（前者是 OpenAI 协议里的叫法）。
    缺 ``id`` 或 ``name`` 时由 ``ToolCall`` 自己报错——调用 id 是「把结果对回调用」
    的唯一凭据，不能猜。
    """
    if isinstance(raw, ToolCall):
        return raw
    if not isinstance(raw, Mapping):
        raise MessageError(
            f"工具调用必须是 ToolCall 或映射，当前为 {type(raw).__name__}"
        )
    arguments = raw.get("args")
    if arguments is None:
        arguments = raw.get("arguments")
    return ToolCall(
        id=str(raw.get("id") or ""),
        name=str(raw.get("name") or ""),
        arguments=arguments or {},
    )



@dataclass(frozen=True)
class Message:
    """一条消息。

    字段组合有硬性约束（见 ``__post_init__``），因为非法组合在下游只会变成难查的
    行为差异：``role=tool`` 却没有 ``tool_call_id`` 时，工具结果无法对回调用，反向
    也就无从判断哪次执行成功。
    """

    role: Role
    content: tuple[ContentBlock, ...] = ()
    name: Optional[str] = None
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: Optional[str] = None
    meta: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "role", Role(self.role))
        object.__setattr__(self, "content", tuple(self.content))
        # 工具调用在构造期就规范成 ToolCall：下游（工具执行节点、事件推送、
        # 序列化）读到的永远是对象，不必再判「这句是对象还是字典」。
        object.__setattr__(self, "tool_calls", tuple(_tool_call_of(tc) for tc in self.tool_calls))
        object.__setattr__(self, "meta", _frozen(self.meta))

        if self.tool_calls and self.role is not Role.ASSISTANT:
            raise MessageError(f"只有 assistant 可以发起工具调用，当前 role={self.role.value}")
        if self.role is Role.TOOL and not self.tool_call_id:
            raise MessageError("role=tool 的消息必须带 tool_call_id，否则结果无法对回调用")
        if self.role is not Role.TOOL and self.tool_call_id:
            raise MessageError(f"只有 role=tool 可以带 tool_call_id，当前 role={self.role.value}")

    def __reduce__(self):
        """支持 pickle / 深拷贝。

        图状态里的消息会进检查点（LangGraph 的 SqliteSaver、SDK 的
        ``CheckpointStore``、``copy.deepcopy``），所以必须是可序列化的值对象。
        三个 ``MappingProxyType`` 字段（自身与内含块）在这里转成普通 dict。
        """
        return (
            _rebuild_message,
            (
                self.role.value,
                tuple(self.content),
                self.name,
                tuple(self.tool_calls),
                self.tool_call_id,
                dict(self.meta),
            ),
        )

    # ------------------------------------------------------------------ 便捷构造
    @classmethod
    def system(cls, text: str, **kwargs: Any) -> Message:
        return cls(role=Role.SYSTEM, content=(ContentBlock.text_block(text),), **kwargs)

    @classmethod
    def user(cls, text: Optional[str] = None, *blocks: ContentBlock, **kwargs: Any) -> Message:
        content: list[ContentBlock] = []
        if text is not None:
            content.append(ContentBlock.text_block(text))
        content.extend(blocks)
        return cls(role=Role.USER, content=tuple(content), **kwargs)

    @classmethod
    def assistant(
        cls,
        text: Optional[str] = None,
        *,
        tool_calls: Iterable[ToolCall] = (),
        **kwargs: Any,
    ) -> Message:
        """assistant 消息：``text`` 与 ``tool_calls`` 可以同时存在（边说明边调用）。"""
        content = (ContentBlock.text_block(text),) if text is not None else ()
        return cls(role=Role.ASSISTANT, content=content, tool_calls=tuple(tool_calls), **kwargs)

    @classmethod
    def tool_result(cls, tool_call_id: str, text: str, **kwargs: Any) -> Message:
        return cls(
            role=Role.TOOL,
            content=(ContentBlock.text_block(text),),
            tool_call_id=tool_call_id,
            **kwargs,
        )

    @classmethod
    def from_parts(cls, role: Role, parts: Iterable[ContentBlock], **kwargs: Any) -> Message:
        return cls(role=role, content=tuple(parts), **kwargs)

    # -------------------------------------------------------------------- 便捷读取
    @property
    def text(self) -> str:
        """拼接全部 TEXT 块；不含 JSON / 媒体块的文字说明。"""
        return "".join(block.text or "" for block in self.content if block.kind is BlockKind.TEXT)

    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)

    # -------------------------------------------------------------------- 序列化
    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "v": MESSAGE_SCHEMA_VERSION,
            "role": self.role.value,
            "content": [block.to_dict() for block in self.content],
        }
        if self.name is not None:
            data["name"] = self.name
        if self.tool_calls:
            data["tool_calls"] = [call.to_dict() for call in self.tool_calls]
        if self.tool_call_id is not None:
            data["tool_call_id"] = self.tool_call_id
        if self.meta:
            data["meta"] = dict(self.meta)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Message:
        if not isinstance(data, Mapping):
            raise MessageError(f"消息必须是映射，当前为 {type(data).__name__}")
        version = data.get("v", MESSAGE_SCHEMA_VERSION)
        if version != MESSAGE_SCHEMA_VERSION:
            raise UnsupportedMessageVersionError(
                f"消息版本 {version!r} 不受支持（本实现只认 {MESSAGE_SCHEMA_VERSION}）；"
                "历史数据需要先经迁移，不能按当前结构猜测解读"
            )
        try:
            role = Role(data["role"])
        except KeyError as exc:
            raise MessageError("消息缺少 role") from exc
        except ValueError as exc:
            raise MessageError(f"未知角色：{data.get('role')!r}") from exc

        raw_content = data.get("content") or ()
        if isinstance(raw_content, (str, bytes)) or not isinstance(raw_content, Iterable):
            raise MessageError("消息 content 必须是内容块数组")
        content = tuple(ContentBlock.from_dict(block) for block in raw_content)
        tool_calls = tuple(ToolCall.from_dict(call) for call in data.get("tool_calls") or ())
        return cls(
            role=role,
            content=content,
            name=data.get("name"),
            tool_calls=tool_calls,
            tool_call_id=data.get("tool_call_id"),
            meta=data.get("meta") or {},
        )


def _rebuild_content_block(
    kind: str,
    text: Optional[str],
    url: Optional[str],
    mime: Optional[str],
    meta: dict,
) -> ContentBlock:
    """pickle 重建入口（见 ``ContentBlock.__reduce__``）。"""
    return ContentBlock(kind=BlockKind(kind), text=text, url=url, mime=mime, meta=meta)


def _rebuild_tool_call(call_id: str, name: str, arguments: dict) -> ToolCall:
    """pickle 重建入口（见 ``ToolCall.__reduce__``）。"""
    return ToolCall(id=call_id, name=name, arguments=arguments)


def _rebuild_message(
    role: str,
    content: tuple,
    name: Optional[str],
    tool_calls: tuple,
    tool_call_id: Optional[str],
    meta: dict,
) -> Message:
    """pickle 重建入口（见 ``Message.__reduce__``）。"""
    return Message(
        role=Role(role),
        content=content,
        name=name,
        tool_calls=tool_calls,
        tool_call_id=tool_call_id,
        meta=meta,
    )
