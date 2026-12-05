"""stdio 传输：换行分隔的 JSON-RPC。

**这个文件存在的唯一难点不是读写信道，是守住 stdout。**

MCP 规范明确写「MUST NOT 往 stdout 写任何非 MCP 消息」。一次 ``print``、一个
库自带的日志处理器、``logging.basicConfig()`` 默认的 StreamHandler，都会把协议流
打坏——而症状是「客户端随机解析失败」，排查时几乎不可能想到是某行日志跑到了
stdout。

所以 :func:`serve_stdio` 在开工前做一件事：把 ``sys.stdout`` 换成 ``sys.stderr``。
之后整个进程里所有 ``print`` / 默认日志都改道 stderr，而协议写的是换之前就抓好
引用的原始流。这比「要求所有人记得不要 print」可靠——纪律靠不住，改道靠得住。
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import IO, Any, Mapping

from ..jsonrpc import JsonRpcError, error_response, parse_message
from .server import MCPServer

__all__ = ("serve_stdio",)


def _process(
    server: MCPServer, line: str, loop: asyncio.AbstractEventLoop
) -> Mapping[str, Any] | None:
    try:
        message = parse_message(line)
    except JsonRpcError as exc:
        # 解析失败时拿不到 id，按规范回 id=null
        return error_response(None, exc.code, exc.message, exc.data)
    try:
        return loop.run_until_complete(server.handle(message))
    except JsonRpcError as exc:
        return error_response(message.get("id"), exc.code, exc.message, exc.data)


def serve_stdio(
    server: MCPServer,
    *,
    stdin: IO[str] | None = None,
    stdout: IO[str] | None = None,
    stderr: IO[str] | None = None,
) -> int:
    """在标准输入输出上跑 MCP 服务，直到 stdin 关闭。返回回包条数。

    :param stdin: 默认 ``sys.stdin``
    :param stdout: 默认 ``sys.stdout``（并把 ``sys.stdout`` 改道到 stderr）
    :param stderr: 默认 ``sys.stderr``

    传了 ``stdout`` 就不改道 ``sys.stdout``——那是测试路径，测试进程的 stdout
    不该被悄悄换掉。
    """
    if stdout is None:
        # 先把协议出口的引用抓好，再把 sys.stdout 改道
        protocol_out: IO[str] = sys.stdout
        sys.stdout = sys.stderr
        log: IO[str] = sys.stderr
        redirected = True
    else:
        protocol_out = stdout
        log = stderr if stderr is not None else sys.stderr
        redirected = False

    input_stream: IO[str] = stdin if stdin is not None else sys.stdin

    # 直接写 log 流而不是 print：不依赖 sys.stdout 重定向，也不违反
    # 「kernel/gateway 源码不出现 print」的门禁
    log.write(
        "[mcp] stdio 传输已启动：协议走 stdout，日志走 stderr"
        + ("（sys.stdout 已改道，裸打印不会污染协议流）" if redirected else "")
        + "\n"
    )
    log.flush()

    handled = 0
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        while True:
            line = input_stream.readline()
            if not line:
                break  # EOF：客户端关了管道
            if not line.strip():
                continue  # 空行不是错误，跳过
            payload = _process(server, line, loop)
            if payload is None:
                continue  # notification 不回包
            protocol_out.write(json.dumps(payload, ensure_ascii=False) + "\n")
            protocol_out.flush()
            handled += 1
    finally:
        loop.close()

    log.write(f"[mcp] stdio 传输结束，共回包 {handled} 条\n")
    log.flush()
    return handled
