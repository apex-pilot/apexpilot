"""Streamable HTTP 传输（MCP 2025-03-26 规范）。

和旧版 HTTP+SSE 的关键区别：**只有一个端点**，客户端每次 `POST` 发 JSON-RPC，响应直接
在那个 POST 的响应体里回来。响应体有两种形态，必须按 ``content-type`` 分派：

- ``application/json``：一次性消息；
- ``text/event-stream``：一串 SSE 事件，最后那条带 ``result``。

会话用响应头 ``Mcp-Session-Id`` 维持：``initialize`` 的响应里拿到，之后每个请求带上。
**这个头由传输层自己管**，上层客户端不该知道它存在。

``urllib`` 是同步的，所以整个「发请求 + 读响应体」在一个工作线程里跑完，收到的消息通过
``call_soon_threadsafe`` 塞进队列——和两个模型适配器的做法一致，核心包不因此多一个依赖。
"""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.request
from typing import Any, AsyncIterator, Callable, Mapping, Optional

from .errors import MCPConnectionError
from .transport import parse_line

__all__ = ("StreamableHttpTransport",)

_log = logging.getLogger("apexpilot.agentkit.mcp")


class StreamableHttpTransport:
    """一个 MCP 端点（HTTP）。

    :param url: 端点地址（单个 URL，路径由 server 决定）
    :param headers: 额外请求头（鉴权等）；``Mcp-Session-Id`` 由本类维护，不要手填
    """

    __slots__ = (
        "_headers",
        "_header_provider",
        "_loop",
        "_queue",
        "_session_id",
        "_timeout",
        "_url",
    )

    def __init__(
        self,
        url: str,
        *,
        headers: Optional[Mapping[str, str]] = None,
        header_provider: Optional[Callable[[], Mapping[str, str]]] = None,
        timeout: float = 30.0,
    ) -> None:
        if not url or not str(url).startswith(("http://", "https://")):
            raise ValueError(f"url 必须是 http:// 或 https:// 开头的地址，当前为 {url!r}")
        if timeout <= 0:
            raise ValueError(f"timeout 必须为正数，当前为 {timeout}")
        self._url = str(url)
        self._headers = dict(headers or {})
        # 动态头：每个请求前取一次。OAuth 这类会中途过期的凭证必须走这里——
        # 静态 headers 在构造那一刻就固定了，token 一过期，长连接的后续请求全 401。
        self._header_provider = header_provider
        self._timeout = float(timeout)
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._session_id: Optional[str] = None

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()

    async def send(self, message: Mapping[str, Any]) -> None:
        if self._loop is None:
            raise MCPConnectionError("StreamableHttpTransport 尚未 start()")
        # 同步 urllib 丢到线程池：原地调用会阻塞整个事件循环（流式响应可能挂很久）
        await self._loop.run_in_executor(None, self._post, dict(message))

    async def messages(self) -> AsyncIterator[Mapping[str, Any]]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            if isinstance(item, BaseException):
                raise item
            yield item

    async def close(self) -> None:
        # 有会话就礼貌地结束它；DELETE 失败不影响关闭（server 可能没实现）
        if self._session_id and self._loop is not None:
            try:
                await self._loop.run_in_executor(None, self._delete, self._session_id)
            except Exception:  # noqa: BLE001 - 关闭路径不抛
                _log.debug("DELETE 会话失败（已忽略）", exc_info=True)
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, None)
        self._session_id = None

    # ------------------------------------------------------------------ 线程内
    def _post(self, message: Mapping[str, Any]) -> None:
        headers = {
            "content-type": "application/json",
            # 两个都声明：server 可能一次回 JSON，也可能回 SSE 流
            "accept": "application/json, text/event-stream",
            **self._headers,
        }
        if self._header_provider is not None:
            # 本方法已在工作线程里，provider 可以是同步的（OAuthClient.headers 就是）
            try:
                headers.update(dict(self._header_provider() or {}))
            except Exception as exc:  # noqa: BLE001 - 取头失败要告知上层，不能静默发匿名请求
                self._push(MCPConnectionError(f"动态请求头获取失败：{exc}"))
                return
        if self._session_id:
            headers["mcp-session-id"] = self._session_id

        request = urllib.request.Request(
            self._url,
            data=json.dumps(message, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            response = urllib.request.urlopen(request, timeout=self._timeout)
        except urllib.error.HTTPError as exc:
            # HTTP 4xx/5xx 也可能带 JSON-RPC error 体（规范允许）：能解析就交给上层按协议错误处理
            self._push_body(exc.read(), content_type=exc.headers.get("content-type", ""))
            return
        except (urllib.error.URLError, OSError) as exc:
            self._push(MCPConnectionError(f"连接 MCP 端点失败：{exc}"))
            return

        with response:
            session = response.headers.get("Mcp-Session-Id")
            if session:
                self._session_id = session
            # 通知（无 id）不需要响应体：有些 server 对通知直接回 202/204 空体，
            # 把它当 JSON 解析会凭空造出一个连接错误
            if "id" not in message:
                response.read()
                return
            content_type = response.headers.get("content-type", "")
            if "text/event-stream" in content_type.lower():
                self._read_sse(response)
            else:
                self._push_body(response.read(), content_type=content_type)

    def _push_body(self, raw: bytes, *, content_type: str) -> None:
        text = raw.decode("utf-8", "replace")
        if "text/event-stream" in content_type.lower():
            for message in _sse_messages(text.splitlines()):
                self._push(message)
            return
        if not text.strip():
            # 204/205 或通知的响应：空体是合法的，不是错误
            return
        message = parse_line(text)
        if message is None:
            self._push(MCPConnectionError(f"响应体不是合法 JSON-RPC：{text[:200]!r}"))
            return
        self._push(message)

    def _read_sse(self, response: Any) -> None:
        # 逐行读、**逐事件推送**：SSE 是长流，一次性读完会等到流关闭才返回，
        # 而 Streamable HTTP 允许 server 把流一直开着——那就死锁了
        for message in _sse_messages(line.decode("utf-8", "replace") for line in response):
            self._push(message)

    def _delete(self, session_id: str) -> None:
        request = urllib.request.Request(
            self._url,
            headers={"mcp-session-id": session_id, **self._headers},
            method="DELETE",
        )
        with urllib.request.urlopen(request, timeout=self._timeout):
            pass

    def _push(self, item: Any) -> None:
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._queue.put_nowait, item)


def _sse_messages(lines: Any):
    """把 SSE 行**增量**解析成 JSON-RPC 消息（生成器，读一行发一条）。

    一个事件可以有多行 ``data:``，空行表示事件结束；``event:`` / ``id:`` / 注释行忽略
    （MCP 的消息全靠 payload 里的 ``id`` 区分，不依赖 SSE 事件名）。
    """
    buffer: list[str] = []
    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line:
            if buffer:
                message = parse_line("\n".join(buffer))
                if message is not None:
                    yield message
                buffer.clear()
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            buffer.append(line[len("data:") :].lstrip())
    if buffer:
        message = parse_line("\n".join(buffer))
        if message is not None:
            yield message
