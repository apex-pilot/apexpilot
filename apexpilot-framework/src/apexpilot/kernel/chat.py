"""会话与消息：一对多的消息账本——只追加、游标翻页、按 tenant+owner 隔离。

**为什么在 kernel 而不是 modules**：这里只有「怎么存」，没有「怎么用」。消息是回放、
审计、翻页的共同地基，放在某个业务模块里会让其它模块各存一份，然后各自对不上。

**为什么收 ``payload`` 而不是 ``Message``**：kernel 是 L0，``agentkit.message`` 依赖它
而不是相反。收一个 ``Mapping`` 就能同时满足「原样回灌给 Agent」（调用方 ``to_dict()``）
与「不绑定具体序列化格式」两件事；role / text 另外冗余一份，是为了列表页不必每次都解析整份 payload。

三条硬口径（见 ``docs/实施/P3-Chat规格.md``）：

1. **只追加**：协议上没有 update / delete 单条消息。消息是「当时模型看到了什么」的
   唯一证据，可改就等于回放与审计的结论可被事后重写。
2. **``seq`` 游标分页**：``seq`` 由 store 分配，从 1 单调递增。用 offset 在并发写入下
   会重（第 2 页重复第 1 页末尾）或漏（中间插了一条，整页后移）。
3. **越权即不存在**：``ChatScope`` 两段（tenant + owner）都要匹配；不匹配一律
   :class:`ConversationNotFoundError`，不返回「存在但无权」——那等于给了个枚举接口。
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol, Tuple, runtime_checkable

__all__ = (
    "DEFAULT_PAGE_SIZE",
    "MAX_PAGE_SIZE",
    "ChatError",
    "ChatInvalidError",
    "ChatMessage",
    "ChatScope",
    "ChatStore",
    "Conversation",
    "ConversationNotFoundError",
    "InMemoryChatStore",
    "MESSAGE_ROLES",
)

#: 单页默认条数与上限。上限不是性能调优：不设上限的一次请求会把整段历史拉进内存，
#: 而这件事在开发机上永远试不出来。
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100

#: 允许的消息角色。与 ``agentkit.message.Role`` 的取值对齐，但这里不 import 它
#: （kernel 不依赖 agentkit）；多了或少了都说明写库前少了校验。
MESSAGE_ROLES: Tuple[str, ...] = ("system", "user", "assistant", "tool")


def _now() -> str:
    """秒级 ISO 时间戳。用于排序与展示，不参与任何主键。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ChatError(Exception):
    """会话/消息操作失败。``str(exc)`` 形如 ``chat: 说明``。"""

    code = "chat"

    def __init__(self, message: str) -> None:
        super().__init__(f"{self.code}: {message}")


class ChatInvalidError(ChatError):
    """入参不合法：scope 为空、role 未知、分页参数越界、显式 id 撞车。

    这些在落库前就报错，而不是等写了一半才发现——半截写入比直接拒绝难查得多。
    """

    code = "CHAT_INVALID"


class ConversationNotFoundError(ChatError):
    """会话不存在，**或者存在但不属于你**。

    两种情况故意用同一个错误：区分开就等于告诉调用方「这个 id 确实存在，只是不是
    你的」，那就是个可以拿来枚举别人会话的接口。
    """

    code = "CONVERSATION_NOT_FOUND"


@dataclass(frozen=True)
class ChatScope:
    """消息账本的归属：租户 + 所有者，两段都要。

    只有 ``tenant_id``：同租户内谁都能读别人的对话。
    只有 ``owner_id``：跨租户 id 撞了就串（用户名/工号在多个租户重名是常态）。
    """

    tenant_id: str
    owner_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.tenant_id, str) or not self.tenant_id.strip():
            raise ChatInvalidError("tenant_id 必须是非空字符串")
        if not isinstance(self.owner_id, str) or not self.owner_id.strip():
            raise ChatInvalidError("owner_id 必须是非空字符串")


@dataclass(frozen=True)
class Conversation:
    """一条会话。``seq`` 是当前最大消息序号，0 表示还没有消息。"""

    id: str
    scope: ChatScope
    created_at: str
    title: str = ""
    seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "tenant_id": self.scope.tenant_id,
            "owner_id": self.scope.owner_id,
            "title": self.title,
            "created_at": self.created_at,
            "seq": self.seq,
        }


@dataclass(frozen=True)
class ChatMessage:
    """一条已落库的消息。

    ``payload`` 是完整的消息体（调用方给的 ``Message.to_dict()``），``role`` / ``text``
    是给它做的冗余投影：列表页只读这两列，不必解析整份 payload。
    """

    seq: int
    role: str
    text: str
    payload: Mapping[str, Any]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "role": self.role,
            "text": self.text,
            "payload": dict(self.payload),
            "created_at": self.created_at,
        }


def _check_limit(limit: object) -> int:
    if not isinstance(limit, int) or isinstance(limit, bool):
        raise ChatInvalidError(f"limit 必须是整数，当前 {limit!r}")
    if limit < 1:
        raise ChatInvalidError(f"limit 至少为 1，当前 {limit}")
    if limit > MAX_PAGE_SIZE:
        raise ChatInvalidError(f"limit 最多 {MAX_PAGE_SIZE}，当前 {limit}（一次拉太多会撑爆内存）")
    return limit


@runtime_checkable
class ChatStore(Protocol):
    """消息账本的存取协议。五件事：建会话、查会话、列会话、追加、翻页。

    **没有** ``update_message`` / ``delete_message``：不提供这个能力，而不是还没实现。
    宿主接一张表时也该照这个形状——只 INSERT 不 UPDATE，历史才是证据。
    """

    def create(
        self,
        scope: ChatScope,
        *,
        title: str = "",
        conversation_id: str | None = None,
    ) -> Conversation:
        """建会话。``conversation_id`` 显式给出且已存在时抛 :class:`ChatInvalidError`。

        不静默覆盖：撞 id 多半是调用方拼错了键，覆盖等于把别人的历史抹掉。
        """

    def get(self, scope: ChatScope, conversation_id: str) -> Conversation | None:
        """查会话。不存在**或不属于该 scope** 时返回 ``None``。"""

    def list(self, scope: ChatScope, *, limit: int = DEFAULT_PAGE_SIZE) -> Tuple[Conversation, ...]:
        """列该 scope 下的会话，新的在前。"""

    def append(
        self,
        scope: ChatScope,
        conversation_id: str,
        *,
        role: str,
        text: str,
        payload: Mapping[str, Any],
    ) -> ChatMessage:
        """追加一条消息，``seq`` 由本方法分配。

        会话不存在或不属于该 scope 时抛 :class:`ConversationNotFoundError`——
        追加到别人会话里是最需要拦住的一种越权。
        """

    def page(
        self,
        scope: ChatScope,
        conversation_id: str,
        *,
        after_seq: int = 0,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> Tuple[ChatMessage, ...]:
        """按 ``seq > after_seq`` 升序返回一页。游标由上一页最后一条的 ``seq`` 给出。"""


class InMemoryChatStore:
    """进程内实现：一个 dict 装会话、一个 dict 装消息列表。

    够用来跑测试与 demo；生产换一张表即可（协议只有五个方法，且全是「按会话取」）。
    """

    __slots__ = ("_conversations", "_lock", "_messages")

    def __init__(self) -> None:
        self._conversations: dict[str, Conversation] = {}
        self._messages: dict[str, list[ChatMessage]] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ 会话
    def create(
        self,
        scope: ChatScope,
        *,
        title: str = "",
        conversation_id: str | None = None,
    ) -> Conversation:
        conversation_id = conversation_id or f"conv-{uuid.uuid4().hex[:16]}"
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise ChatInvalidError("conversation_id 必须是非空字符串")
        with self._lock:
            if conversation_id in self._conversations:
                raise ChatInvalidError(
                    f"会话 {conversation_id} 已存在；显式指定 id 时不允许覆盖已有历史"
                )
            conversation = Conversation(
                id=conversation_id,
                scope=scope,
                created_at=_now(),
                title=title,
            )
            self._conversations[conversation_id] = conversation
            return conversation

    def get(self, scope: ChatScope, conversation_id: str) -> Conversation | None:
        with self._lock:
            conversation = self._conversations.get(conversation_id)
            # 越权与不存在走同一条路：返回 None，调用方无从区分
            if conversation is None or conversation.scope != scope:
                return None
            return conversation

    def list(self, scope: ChatScope, *, limit: int = DEFAULT_PAGE_SIZE) -> Tuple[Conversation, ...]:
        _check_limit(limit)
        with self._lock:
            mine = [c for c in self._conversations.values() if c.scope == scope]
        # 新的在前：界面上一眼看到最近聊的那个
        mine.sort(key=lambda c: c.created_at, reverse=True)
        return tuple(mine[:limit])

    # ------------------------------------------------------------------ 消息
    def append(
        self,
        scope: ChatScope,
        conversation_id: str,
        *,
        role: str,
        text: str,
        payload: Mapping[str, Any],
    ) -> ChatMessage:
        if role not in MESSAGE_ROLES:
            raise ChatInvalidError(f"未知的消息角色 {role!r}（允许：{list(MESSAGE_ROLES)}）")
        if not isinstance(payload, Mapping):
            raise ChatInvalidError("payload 必须是 Mapping（调用方给 Message.to_dict()）")
        with self._lock:
            conversation = self._conversations.get(conversation_id)
            if conversation is None or conversation.scope != scope:
                raise ConversationNotFoundError(f"会话 {conversation_id} 不存在")
            seq = conversation.seq + 1
            message = ChatMessage(
                seq=seq,
                role=role,
                text=text,
                # 深拷贝一层：调用方之后改自己的 dict 不该影响已落库的历史
                payload=_deep_copy(payload),
                created_at=_now(),
            )
            self._messages.setdefault(conversation_id, []).append(message)
            self._conversations[conversation_id] = replace(conversation, seq=seq)
            return message

    def page(
        self,
        scope: ChatScope,
        conversation_id: str,
        *,
        after_seq: int = 0,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> Tuple[ChatMessage, ...]:
        _check_limit(limit)
        if not isinstance(after_seq, int) or isinstance(after_seq, bool) or after_seq < 0:
            raise ChatInvalidError(f"after_seq 必须是 >= 0 的整数，当前 {after_seq!r}")
        with self._lock:
            conversation = self._conversations.get(conversation_id)
            if conversation is None or conversation.scope != scope:
                raise ConversationNotFoundError(f"会话 {conversation_id} 不存在")
            messages = self._messages.get(conversation_id, ())
            return tuple(m for m in messages if m.seq > after_seq)[:limit]

    def __len__(self) -> int:
        with self._lock:
            return len(self._conversations)


def _deep_copy(payload: Mapping[str, Any]) -> dict[str, Any]:
    """够用的深拷贝：``json`` 往返。

    ``copy.deepcopy`` 也能做，但 payload 允许出现的只有 JSON 值——用 json 往返顺带
    把「不可序列化的东西混进消息」这件事在写库时就拦下来。
    """
    import json

    try:
        return json.loads(json.dumps(payload, ensure_ascii=False))
    except (TypeError, ValueError) as exc:
        raise ChatInvalidError(f"payload 必须是 JSON 可序列化的，当前失败于 {exc}") from exc
