"""对话编排：建会话、追加消息、游标翻页，以及与 Agent 串成一次完整对话。

**存储与编排分开**：``kernel.chat`` 只管「怎么存」，这里管「怎么用」——把
``ChatMessage.payload`` 还原成 ``Message`` 喂给 Agent、把「不存在」统一成异常、
把流式的落库口径钉死。

**为什么 ``stream_chat`` 自己不做 SSE**：它只产出抽象事件。SSE 编码属于适配层，
让编排层直接吐 ``text/event-stream`` 会让「换一种传输」变成改业务代码。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import AsyncIterator

from apexpilot.agentkit.agent import Agent, AgentEvent, EventType
from apexpilot.agentkit.message import Message
from apexpilot.kernel.chat import (
    DEFAULT_PAGE_SIZE,
    ChatInvalidError,
    ChatMessage,
    ChatScope,
    ChatStore,
    Conversation,
    ConversationNotFoundError,
)

__all__ = ("ChatEvent", "ChatPage", "ChatService")

#: 一次对话带多少条历史给 Agent。取**最近**这么多条，不是最早的一页——
#: 长会话里「从头取一页」等于让模型永远看不到刚说的话。
#: 真正的窗口策略归 ``Agent.memory``（截断 + 可选摘要压缩），这里只负责把上限卡住。
HISTORY_WINDOW = 50


@dataclass(frozen=True)
class ChatPage:
    """一页历史。

    ``has_more`` 不需要多取一条来判断：``seq`` 由 store 单调分配且消息不可删，
    所以「当前最大 seq 是否大于本页最后一条」就是准确答案。
    """

    conversation: Conversation
    messages: tuple[ChatMessage, ...]
    next_after: int
    has_more: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "conversation": self.conversation.to_dict(),
            "messages": [message.to_dict() for message in self.messages],
            "next_after": self.next_after,
            "has_more": self.has_more,
        }


@dataclass(frozen=True)
class ChatEvent:
    """``stream_chat`` 吐出的一个事实。

    ``kind`` 取值：
    - ``user_appended``：用户那句话已落库（先落库再问模型，中途失败也不丢用户输入）
    - ``agent_event``：Agent 的原始事件，原样透传（``agent_event`` 字段）
    - ``assistant_appended``：最终答复已落库（只有流**完整消费完**才会出现）
    - ``aborted``：流结束了却没拿到最终消息，**什么都没落库**
    """

    kind: str
    message: ChatMessage | None = None
    agent_event: AgentEvent | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {"kind": self.kind}
        if self.message is not None:
            data["message"] = self.message.to_dict()
        if self.agent_event is not None:
            event = self.agent_event
            data["agent_event"] = {
                "type": event.type.value,
                "step": event.step,
                "text": event.text,
            }
        if self.reason:
            data["reason"] = self.reason
        return data


class ChatService:
    """对话的门面。调用方只面对它，不用关心 store 是内存还是数据库。"""

    __slots__ = ("_store",)

    def __init__(self, store: ChatStore) -> None:
        self._store = store

    # ------------------------------------------------------------------ 会话
    def create(
        self,
        scope: ChatScope,
        *,
        title: str = "",
        conversation_id: str | None = None,
    ) -> Conversation:
        return self._store.create(scope, title=title, conversation_id=conversation_id)

    def list(self, scope: ChatScope, *, limit: int = DEFAULT_PAGE_SIZE) -> tuple[Conversation, ...]:
        return self._store.list(scope, limit=limit)

    def get(self, scope: ChatScope, conversation_id: str) -> Conversation:
        """取会话，不存在或不属于该 scope 一律抛 :class:`ConversationNotFoundError`。

        和 store 的 ``get`` 返回 ``None`` 分开：store 是「查得到吗」，这里是「能不能
        用它」——调用方要的是后者，而把 ``None`` 一路传下去只会让每个调用点各写一遍判断。
        """
        conversation = self._store.get(scope, conversation_id)
        if conversation is None:
            raise ConversationNotFoundError(f"会话 {conversation_id} 不存在")
        return conversation

    # ------------------------------------------------------------------ 消息
    def append(self, scope: ChatScope, conversation_id: str, message: Message) -> ChatMessage:
        """追加一条消息。``seq`` 由 store 分配，调用方给不了。"""
        if not isinstance(message, Message):
            raise ChatInvalidError(
                f"只能追加 Message，收到 {type(message).__name__}；"
                "需要 dict 的话先 Message.from_dict 再传"
            )
        return self._store.append(
            scope,
            conversation_id,
            role=message.role.value,
            text=message.text,
            payload=message.to_dict(),
        )

    def page(
        self,
        scope: ChatScope,
        conversation_id: str,
        *,
        after_seq: int = 0,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> ChatPage:
        conversation = self.get(scope, conversation_id)
        messages = self._store.page(
            scope, conversation_id, after_seq=after_seq, limit=limit
        )
        last = messages[-1].seq if messages else after_seq
        return ChatPage(
            conversation=conversation,
            messages=messages,
            next_after=last,
            has_more=conversation.seq > last,
        )

    def messages(
        self,
        scope: ChatScope,
        conversation_id: str,
        *,
        after_seq: int = 0,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> tuple[Message, ...]:
        """把落库的记录还原成 ``Message``，可直接喂给 Agent。"""
        page = self.page(scope, conversation_id, after_seq=after_seq, limit=limit)
        return tuple(Message.from_dict(message.payload) for message in page.messages)

    # ------------------------------------------------------------------ 流式
    async def stream_chat(
        self,
        scope: ChatScope,
        conversation_id: str,
        text: str,
        *,
        agent: Agent,
    ) -> AsyncIterator[ChatEvent]:
        """追加用户消息 → 跑 Agent → 落库最终答复。

        落库顺序是刻意的：**用户那句先落库**。模型挂了、网络断了，用户输入仍然在——
        反过来的话「我说的话消失了」是最难解释的故障。

        只有流完整消费完才落 assistant：半截答复进历史会污染下一轮上下文，
        与 tape（``agentkit.replay``）的写入口径一致。
        """
        if not isinstance(text, str) or not text.strip():
            raise ChatInvalidError("text 不能为空：空消息落库后只会让下一轮模型困惑")

        # 先确认会话能进得去，再开始追加：追加到一半才发现越权会留下半截历史
        conversation = self.get(scope, conversation_id)

        user = self.append(scope, conversation_id, Message.user(text))
        yield ChatEvent(kind="user_appended", message=user)

        # 取最近一窗：seq 连续，所以「当前最大 seq 往前数」就是最近那一批
        start = max(0, user.seq - HISTORY_WINDOW)
        history = self.messages(
            scope, conversation_id, after_seq=start, limit=HISTORY_WINDOW
        )

        final: Message | None = None
        async for event in agent.astream(history):
            if event.type is EventType.FINAL and event.message is not None:
                final = event.message
            yield ChatEvent(kind="agent_event", agent_event=event)

        if final is None:
            # 流结束了却没有最终消息：不落库，也不假装成功
            yield ChatEvent(
                kind="aborted",
                reason=f"agent 流结束但没给 final（会话 {conversation.id} 只留下用户消息）",
            )
            return

        assistant = self.append(scope, conversation_id, final)
        yield ChatEvent(kind="assistant_appended", message=assistant)
