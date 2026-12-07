"""旧版 HTTP+SSE 传输（MCP 2024-11-05 规范）。

已被 Streamable HTTP 取代，但真实世界里还有 server 只认它，所以留着。

流程和另外两种都不一样：

1. `GET {url}` 建一条 SSE **长连接**；
2. 流里第一个事件是 ``event: endpoint``，``data`` 是**相对路径**的投递地址；
3. 之后客户端 ``POST`` 到那个地址发请求——**注意 POST 只负责投递**，通常回 202 空体；
4. 真正的响应从**那条长连接**流回来，靠 JSON-RPC 的 ``id`` 关联。

第 3、4 点是它和 Streamable HTTP 最大的区别，也是为什么 ``Transport`` 必须抽象成
「消息流」而不是 request/response——POST 的响应体里根本没有结果。
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import threading
import urllib.error
import urllib.request
from typing import Any, AsyncIterator, Mapping, Optional
from urllib.parse import urljoin

from .errors import MCPConnectionError
from .transport import parse_line

__all__ = ("LegacySseTransport",)

_log = logging.getLogger("apexpilot.agentkit.mcp")


class LegacySseTransport:
    """旧版 HTTP+SSE 端点。

    :param url: SSE 长连接的地址（通常是 ``.../sse``）
    :param headers: 额外请求头（鉴权等）
    """

    __slots__ = (
        "_closed",
        "_headers",
        "_loop",
        "_post_url",
        "_queue",
        "_ready",
        "_response",
        "_timeout",
        "_url",
    )

    def __init__(
        self,
        url: str,
        *,
        headers: Optional[Mapping[str, str]] = None,
        timeout: float = 30.0,
    ) -> None:
        if not url or not str(url).startswith(("http://", "https://")):
            raise ValueError(f"url 必须是 http:// 或 https:// 开头的地址，当前为 {url!r}")
        if timeout <= 0:
            raise ValueError(f"timeout 必须为正数，当前为 {timeout}")
        self._url = str(url)
        self._headers = dict(headers or {})
        self._timeout = float(timeout)
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._ready: Optional[asyncio.Future[None]] = None
        self._post_url: Optional[str] = None
        self._response: Any = None
        self._closed = False

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._ready = self._loop.create_future()
        # 长连接必须由独立线程持有：``urlopen`` 是阻塞的，而它要活到会话结束
        threading.Thread(target=self._run_stream, name="mcp-sse", daemon=True).start()
        try:
            await asyncio.wait_for(self._ready, timeout=self._timeout)
        except asyncio.TimeoutError:
            await self.close()
            raise MCPConnectionError(
                f"{self._timeout}s 内没等到 SSE 的 endpoint 事件：{self._url}"
            ) from None
        if self._post_url is None:
            raise MCPConnectionError("SSE 流没有给出 endpoint，无法投递请求")

    async def send(self, message: Mapping[str, Any]) -> None:
        loop = self._loop
        if loop is None or self._post_url is None:
            raise MCPConnectionError("LegacySseTransport 尚未 start()（或没有 endpoint）")
        await loop.run_in_executor(None, self._post, dict(message))

    async def messages(self) -> AsyncIterator[Mapping[str, Any]]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            if isinstance(item, BaseException):
                raise item
            yield item

    async def close(self) -> None:
        self._closed = True
        response = self._response
        self._response = None
        if response is not None:
            self._interrupt(response)
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, None)

    # ------------------------------------------------------------------ 线程内
    def _run_stream(self) -> None:
        headers = {"accept": "text/event-stream", **self._headers}
        request = urllib.request.Request(self._url, headers=headers, method="GET")
        try:
            response = urllib.request.urlopen(request, timeout=None)
        except (urllib.error.URLError, OSError) as exc:
            self._push(MCPConnectionError(f"建立 SSE 连接失败：{exc}"))
            self._resolve_ready()
            return

        self._response = response
        try:
            with response:
                for event, data in _sse_events(
                    line.decode("utf-8", "replace") for line in response
                ):
                    if event == "endpoint":
                        # 相对路径！不 urljoin 就会 POST 到一个不存在的绝对路径
                        self._post_url = urljoin(self._url, data.strip())
                        self._resolve_ready()
                        continue
                    message = parse_line(data)
                    if message is not None:
                        self._push(message)
        except Exception as exc:  # noqa: BLE001 - 长连接断掉是正常结局
            if not self._closed:
                self._push(MCPConnectionError(f"SSE 流中断：{type(exc).__name__}: {exc}"))
        finally:
            self._resolve_ready()  # 没等到 endpoint 就断了：别让 start() 一直等
            if not self._closed:
                self._push(MCPConnectionError("SSE 流已结束"))

    def _post(self, message: Mapping[str, Any]) -> None:
        assert self._post_url is not None
        request = urllib.request.Request(
            self._post_url,
            data=json.dumps(message, ensure_ascii=False).encode("utf-8"),
            headers={"content-type": "application/json", **self._headers},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                # 旧版协议的 POST 回**空体 + 202**：这不是错误，结果在长连接上
                response.read()
        except urllib.error.HTTPError as exc:
            body = exc.read()
            message_body = parse_line(body.decode("utf-8", "replace"))
            if message_body is not None:
                self._push(message_body)
            else:
                self._push(MCPConnectionError(f"投递请求失败：HTTP {exc.code}"))
        except (urllib.error.URLError, OSError) as exc:
            self._push(MCPConnectionError(f"投递请求失败：{exc}"))

    # ------------------------------------------------------------------ 内部
    def _interrupt(self, response: Any) -> None:
        """用 ``shutdown`` 唤醒阻塞在 ``recv`` 的读线程。

        **不能直接 ``response.close()``**：读线程正持有 ``BufferedReader`` 的内部锁，
        而 close() 要拿同一把锁 → 两个线程互等（macOS 上必现，实测卡死了整条测试）。
        shutdown 只动 fd、不碰锁，会立刻让阻塞的 recv 返回 EOF；真正的 close 由读线程
        在 ``with response`` 退出时自己做——那时它是唯一持有者，不会死锁。
        """
        sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            _log.debug("shutdown SSE socket 失败（已关闭）", exc_info=True)

    def _resolve_ready(self) -> None:
        loop = self._loop
        ready = self._ready
        if loop is None or ready is None or ready.done():
            return
        loop.call_soon_threadsafe(lambda: None if ready.done() else ready.set_result(None))

    def _push(self, item: Any) -> None:
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._queue.put_nowait, item)


def _sse_events(lines: Any):
    """增量解析 SSE：yield ``(event_name, data)``，空行表示一个事件结束。"""
    event = "message"
    buffer: list[str] = []
    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line:
            if buffer:
                yield event, "\n".join(buffer)
            event = "message"
            buffer.clear()
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event = line[len("event:") :].strip()
        elif line.startswith("data:"):
            buffer.append(line[len("data:") :].lstrip())
    if buffer:
        yield event, "\n".join(buffer)
