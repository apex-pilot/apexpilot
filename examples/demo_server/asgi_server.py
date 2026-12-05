"""标准库 ASGI server：只为 demo 能零依赖跑起来。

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

        sent: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        asyncio.run(self.server.apex_app(scope, receive, send))

        status = 500
        headers: list[tuple[bytes, bytes]] = []
        payload = b""
        for message in sent:
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = message["headers"]
            elif message["type"] == "http.response.body":
                payload += message.get("body", b"")

        self.send_response(status)
        for raw_name, raw_value in headers:
            name = raw_name.decode("latin-1")
            # 自己算 content-length：ASGI 那边可能没给，给了也可能与实际长度不符
            if name.lower() == "content-length":
                continue
            self.send_header(name, raw_value.decode("latin-1"))
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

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
