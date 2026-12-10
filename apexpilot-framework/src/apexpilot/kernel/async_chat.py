"""会话与消息账本（异步）。

``chat.py`` 的 ``ChatStore`` 是同步的（``InMemoryChatStore`` 用线程锁）。宿主如果已经有
异步连接池（SQLAlchemy async engine、aiomysql、asyncpg），把同步实现塞进事件循环就是在
循环里做同步 IO —— 单机单会话无感，多会话并发时一个慢查询卡住所有对话。

本模块给同一套语义提供异步版本：

- :class:`AsyncChatStore` —— 协议，五个方法一一对应，语义逐条相同
- :class:`AsyncInMemoryChatStore` —— 进程内实现，内部复用同步实现，语义天然一致

两套并存是刻意的：同步宿主（脚本、测试、CLI）不该被迫起事件循环，异步宿主（服务端）
不该被迫在循环里阻塞。用哪套由构造处决定，不在运行期判断。

## 「只追加」这条约束在异步版里同样成立

协议没有 ``update_message`` / ``delete_message``，异步版也没有。宿主接一张表时也该照这个
形状——只 INSERT 不 UPDATE，历史才是证据。
"""

from __future__ import annotations

from typing import Any, Mapping, Protocol, Tuple, runtime_checkable

from .chat import (
    DEFAULT_PAGE_SIZE,
    ChatMessage,
    ChatScope,
    Conversation,
    InMemoryChatStore,
)

__all__ = ("AsyncChatStore", "AsyncInMemoryChatStore")


@runtime_checkable
class AsyncChatStore(Protocol):
    """消息账本的存取协议（异步）。五件事：建会话、查会话、列会话、追加、翻页。"""

    async def create(
        self,
        scope: ChatScope,
        *,
        title: str = "",
        conversation_id: str | None = None,
    ) -> Conversation:
        """建会话。``conversation_id`` 显式给出且已存在时抛 :class:`ChatInvalidError`。

        不静默覆盖：撞 id 多半是调用方拼错了键，覆盖等于把别人的历史抹掉。
        """
        ...  # pragma: no cover - 协议声明

    async def get(self, scope: ChatScope, conversation_id: str) -> Conversation | None:
        """查会话。不存在**或不属于该 scope** 时返回 ``None``。"""
        ...  # pragma: no cover - 协议声明

    async def list(  # noqa: A003 - 与同步协议同名，改名会让两套接口对不上
        self, scope: ChatScope, *, limit: int = DEFAULT_PAGE_SIZE
    ) -> Tuple[Conversation, ...]:
        """列该 scope 下的会话，新的在前。"""
        ...  # pragma: no cover - 协议声明

    async def append(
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
        ...  # pragma: no cover - 协议声明

    async def page(
        self,
        scope: ChatScope,
        conversation_id: str,
        *,
        after_seq: int = 0,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> Tuple[ChatMessage, ...]:
        """按 ``seq > after_seq`` 升序返回一页。游标由上一页最后一条的 ``seq`` 给出。"""
        ...  # pragma: no cover - 协议声明


class AsyncInMemoryChatStore:
    """进程内实现：包装同步实现。

    不自己再写一遍存储逻辑——同一份校验、同一份序号分配、同一份深拷贝，才不会出现
    「同步版拦住了、异步版漏了」这类只在一边复现的差异。
    """

    def __init__(self) -> None:
        self._inner = InMemoryChatStore()

    async def create(
        self,
        scope: ChatScope,
        *,
        title: str = "",
        conversation_id: str | None = None,
    ) -> Conversation:
        return self._inner.create(scope, title=title, conversation_id=conversation_id)

    async def get(self, scope: ChatScope, conversation_id: str) -> Conversation | None:
        return self._inner.get(scope, conversation_id)

    async def list(  # noqa: A003 - 与同步协议同名
        self, scope: ChatScope, *, limit: int = DEFAULT_PAGE_SIZE
    ) -> Tuple[Conversation, ...]:
        return self._inner.list(scope, limit=limit)

    async def append(
        self,
        scope: ChatScope,
        conversation_id: str,
        *,
        role: str,
        text: str,
        payload: Mapping[str, Any],
    ) -> ChatMessage:
        return self._inner.append(
            scope, conversation_id, role=role, text=text, payload=payload
        )

    async def page(
        self,
        scope: ChatScope,
        conversation_id: str,
        *,
        after_seq: int = 0,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> Tuple[ChatMessage, ...]:
        return self._inner.page(
            scope, conversation_id, after_seq=after_seq, limit=limit
        )

    def __len__(self) -> int:
        return len(self._inner)
