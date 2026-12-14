"""标准库 ASGI server：只为 demo 能不装第三方依赖跑起来。

生产请用 uvicorn / hypercorn。这里主动牺牲了性能与并发（每个请求起一个
``asyncio.run``），换取「clone 下来 ``python -m demo_server`` 就能跑」。

它还有一个实际用途：**验证 ASGI 实现本身是对的**——如果这个 60 行的宿能
正确驱动 ``adapters/http``，那它被挂到 uvicorn 下也一定能跑。
"""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

__all__ = ("serve",)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: Any

    def do_GET(self) -> None:  # noqa: N802 - 标准库回调命名
        self._serve("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._serve("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._serve("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._serve("DELETE")

    def _serve(self, method: str) -> None:
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length) if length else b""

        path, _, query = self.path.partition("?")
        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "query_string": query.encode("latin-1"),
            "headers": [
                (key.lower().encode("latin-1"), value.encode("latin-1"))
                for key, value in self.headers.items()
            ],
        }

        state: dict[str, Any] = {
            "started": False,
            "streaming": False,
            "status": 500,
            "headers": [],
            "payload": b"",
        }

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": body, "more_body": False}

        def _emit_head(*, streaming: bool, length: int = 0) -> None:
            """发响应头。

            流式和一次性必须区别对待：流式发不出 content-length（长度未知），
            只能靠 close 划边界；一次性必须给 content-length——不给的话客户端
            会一直等连接关闭，每个请求白等一个超时（这个 bug 真发生过）。
            """
            self.send_response(state["status"])
            for raw_name, raw_value in state["headers"]:
                name = raw_name.decode("latin-1")
                if name.lower() in ("content-length", "transfer-encoding", "connection"):
                    continue
                self.send_header(name, raw_value.decode("latin-1"))
            if streaming:
                self.send_header("connection", "close")
                self.close_connection = True
            else:
                self.send_header("content-length", str(length))
            self.end_headers()

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                state["status"] = message["status"]
                state["headers"] = message["headers"]
                return
            if message["type"] != "http.response.body":
                return

            chunk = message.get("body", b"")
            more = bool(message.get("more_body", False))

            # 流式起点：收到第一个「还有后续」的包，就立刻发头并把数据推出去
            if more and not state["started"]:
                state["started"] = True
                state["streaming"] = True
                _emit_head(streaming=True)
                if chunk:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                return

            if state["streaming"]:
                if chunk:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                return

            # 一次性响应：先攒，攒齐了才知道 content-length
            state["payload"] += chunk
            if not more:
                state["started"] = True
                _emit_head(streaming=False, length=len(state["payload"]))
                if state["payload"]:
                    self.wfile.write(state["payload"])
                    self.wfile.flush()

        asyncio.run(self.server.apex_app(scope, receive, send))

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 标准库签名
        """关掉默认的每请求日志。要观测请接 ``kernel/trace`` 或 access log。"""


def serve(app: Any, *, host: str = "127.0.0.1", port: int = 8000) -> None:
    """阻塞启动。``app`` 是任意 ASGI callable。"""
    server = ThreadingHTTPServer((host, port), _Handler)
    server.apex_app = app  # type: ignore[attr-defined]
    print(f"ASGI demo 监听 http://{host}:{port}（生产请换 uvicorn）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        server.server_close()
