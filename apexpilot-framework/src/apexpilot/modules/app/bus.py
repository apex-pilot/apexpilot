"""Agent 间信箱：点对点投递 + 请求/应答，全部在同一事件循环内。

## 为什么需要它

多 Agent 编排里，子 Agent 之间常常要「问一句再继续」——例如写代码的那个要先问
查资料的那个「这个接口的字段名是什么」。让它们各自持有一份对方的引用，会把
拓扑写死在构造函数里；改成总线后，注册/注销只影响「谁能被问到」。

## 两条通道，不是一条

每个 Agent 有**两个队列**：``inbox``（收到的问题）和 ``replies``（收到的答复）。
合成一个队列看着更省事，但问题在于「谁在等哪一条」：应答是发给**提问方**的，
而提问方此刻正阻塞等答复。两路分开后：

- 提问方 ``ask()`` = 投到对方 inbox + 等自己的 replies；
- 应答方 ``receive()`` 拿到问题，处理完 ``reply()`` 回提问方。

一条队列也能做（靠消息类型分流），代价是接收方必须自己把不属于自己的答复再
塞回去——那种「先取出再放回」的写法在并发下会丢消息。

## 边界

- **只在同一事件循环内**。跨进程/跨机器请走 ``gateway.event``（有序列号与重放）或
  A2A（有任务状态机）。本模块不序列化任何东西，只搬运内存对象。
- **超时即 ``None``**，不抛异常：一个 Agent 没回话是常态（它可能在跑长任务），
  把「没回」做成异常会让调用方到处写 try。
- **不做背压**：队列无上限。问答流量天然很低（一问一答 + 超时），加上限反而会把
  注册环节搞成阻塞点。真要控量，在调用侧限并发。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Mapping, Optional

__all__ = ("AgentBus",)

logger = logging.getLogger(__name__)


class AgentBus:
    """进程内 Agent 信箱总线（注册、投递、请求/应答）。"""

    __slots__ = ("_inboxes", "_replies", "_meta")

    def __init__(self) -> None:
        self._inboxes: Dict[str, asyncio.Queue[dict]] = {}
        self._replies: Dict[str, asyncio.Queue[dict]] = {}
        self._meta: Dict[str, Mapping[str, Any]] = {}

    # ── 注册 ──

    def register(
        self, agent_name: str, metadata: Optional[Mapping[str, Any]] = None
    ) -> asyncio.Queue:
        """注册一个 Agent，返回它的 inbox 队列。

        重复注册视为**重置**：旧队列里未读的消息会被丢弃。这一点是刻意的——
        重名意味着「这个位置换人了」，把上一任的待办丢给新来的只会串话。
        """
        if not agent_name or not str(agent_name).strip():
            raise ValueError("agent_name 不能为空")
        inbox: asyncio.Queue = asyncio.Queue()
        self._inboxes[agent_name] = inbox
        self._replies[agent_name] = asyncio.Queue()
        self._meta[agent_name] = dict(metadata or {})
        logger.info("[AgentBus] 已注册: %s", agent_name)
        return inbox

    def unregister(self, agent_name: str) -> None:
        """注销（未注册时静默返回，便于收尾路径重复调用）。"""
        self._inboxes.pop(agent_name, None)
        self._replies.pop(agent_name, None)
        self._meta.pop(agent_name, None)

    def is_registered(self, agent_name: str) -> bool:
        return agent_name in self._inboxes

    def registered(self) -> List[str]:
        """已注册的 Agent 名单（注册顺序）。"""
        return list(self._inboxes.keys())

    def metadata_of(self, agent_name: str) -> Mapping[str, Any]:
        return self._meta.get(agent_name, {})

    # ── 投递 ──

    async def send(self, to: str, message: Mapping[str, Any], *, from_agent: str = "") -> bool:
        """把一条消息投进 ``to`` 的 inbox；对方不存在返回 ``False``。

        信封固定三元组 ``from / message / timestamp``：接收方不必知道发送方是谁
        写在消息体的哪个字段里。
        """
        inbox = self._inboxes.get(to)
        if inbox is None:
            logger.warning("[AgentBus] 目标不存在: %s", to)
            return False
        await inbox.put(
            {
                "from": from_agent,
                "message": dict(message),
                "timestamp": asyncio.get_running_loop().time(),
            }
        )
        return True

    async def receive(self, agent_name: str, *, timeout: Optional[float] = 30.0) -> Optional[dict]:
        """等一条 inbox 消息；超时或不存在的 Agent 返回 ``None``。"""
        inbox = self._inboxes.get(agent_name)
        if inbox is None:
            return None
        return await _get_with_timeout(inbox, timeout)

    async def reply(self, to: str, payload: Mapping[str, Any]) -> bool:
        """把答复投进 ``to`` 的 replies 队列（``to`` 是**提问方**）。"""
        replies = self._replies.get(to)
        if replies is None:
            return False
        await replies.put(dict(payload))
        return True

    async def receive_reply(
        self, agent_name: str, *, timeout: Optional[float] = 60.0
    ) -> Optional[dict]:
        """等一条发给自己（``agent_name``）的答复；超时返回 ``None``。"""
        replies = self._replies.get(agent_name)
        if replies is None:
            return None
        return await _get_with_timeout(replies, timeout)

    # ── 一次完整的问答 ──

    async def ask(
        self,
        to: str,
        question: str,
        *,
        from_agent: str,
        timeout: Optional[float] = 60.0,
    ) -> Optional[dict]:
        """投问题并等答复；对方不在线或超时返回 ``None``。

        这是 ``send`` + ``receive_reply`` 的组合。组合放在 SDK 而不是各宿主自己写，
        是因为中间那条「先判断在不在线、再投、再等」的顺序一旦抄错，
        症状是「问了但永远收不到回音」——而它不报错。
        """
        if not self.is_registered(to):
            return None
        if not await self.send(
            to, {"type": "question", "content": question}, from_agent=from_agent
        ):
            return None
        return await self.receive_reply(from_agent, timeout=timeout)


async def _get_with_timeout(queue: asyncio.Queue, timeout: Optional[float]) -> Optional[dict]:
    if timeout is None:
        return await queue.get()
    try:
        return await asyncio.wait_for(queue.get(), timeout=timeout)
    except asyncio.TimeoutError:
        return None
