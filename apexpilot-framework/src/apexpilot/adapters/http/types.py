"""HTTP 接入层的基础类型。

``Request`` / ``Response`` 是**业务契约**：处理器只认这两个类型，不认框架。
ASGI 协议层（scope/receive/send、body 流、响应发送）由 :mod:`~apexpilot.adapters.http.app`
交给 Starlette 处理，所以换底座不需要动任何一个处理器。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any

__all__ = ("Request", "Response")


class Request:
    """一次入站请求。除认证结果外，其余字段在构造后不再变化。"""

    __slots__ = ("_principal", "body", "headers", "method", "params", "path", "query", "_app")

    def __init__(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        query: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        body: bytes = b"",
        app_state: Any = None,
    ) -> None:
        self.method = method.upper()
        self.path = path
        self.params: Mapping[str, str] = dict(params or {})
        self.query: Mapping[str, str] = dict(query or {})
        #: 键统一小写：HTTP 头本身不区分大小写，不归一化会让「取不到头」变成随机事件
        self.headers: Mapping[str, str] = {k.lower(): v for k, v in (headers or {}).items()}
        self.body = body
        self._app = app_state
        self._principal: Any = None

    @property
    def app_state(self) -> Any:
        """挂载进来的共享状态（如 AuthGateway、Meter）。"""
        return self._app

    @property
    def principal(self) -> Any:
        """认证后的身份。匿名模式或公开路径上为 ``None``。"""
        return self._principal

    def set_principal(self, principal: Any) -> None:
        self._principal = principal

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())

    def bearer_token(self) -> str | None:
        """从 ``Authorization: Bearer xxx`` 取令牌。"""
        raw = self.header("authorization")
        if not raw:
            return None
        parts = raw.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        token = parts[1].strip()
        return token or None

    def client_ip(self) -> str:
        """客户端 IP。优先 ``X-Forwarded-For`` 首段（反向代理场景）。

        **注意**：这个头可被客户端伪造。只有在可信代理后面才应采信，否则应由
        反向代理覆写它。
        """
        forwarded = self.header("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
        raw = self.headers.get("x-real-ip")
        return raw.strip() if raw else ""

    def json(self) -> Any:
        """解析 JSON body。空 body 返回 ``None``。"""
        if not self.body:
            return None
        return json.loads(self.body.decode("utf-8"))


@dataclass(frozen=True)
class Response:
    """一次出站响应。

    ``stream`` 非 ``None`` 时走分块发送（SSE / 大文件）；此时 ``body`` 被忽略。
    一次性响应仍用 ``body``——两者不混用，避免「到底发了多少」靠推断。
    """

    status: int
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)
    #: 分块体。用于 SSE、流式下载等需要“先发头、后慢慢发数据”的场景。
    stream: AsyncIterator[bytes] | None = None

    @classmethod
    def json(
        cls, payload: Any, *, status: int = 200, headers: Mapping[str, str] | None = None
    ) -> Response:
        merged = {"content-type": "application/json; charset=utf-8"}
        merged.update(headers or {})
        return cls(
            status=status,
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=merged,
        )

    @classmethod
    def error(
        cls,
        status: int,
        code: str,
        message: str,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> Response:
        """统一错误体。``code`` 机器可读，``message`` 给人看。"""
        return cls.json(
            {"error": {"code": code, "message": message}}, status=status, headers=headers
        )

    @classmethod
    def text(cls, text: str, *, status: int = 200) -> Response:
        return cls(
            status=status,
            body=text.encode("utf-8"),
            headers={"content-type": "text/plain; charset=utf-8"},
        )

    @classmethod
    def empty(cls, status: int = 204, *, headers: Mapping[str, str] | None = None) -> Response:
        """无体响应（如 202 Accepted、204 No Content）。"""
        return cls(status=status, body=b"", headers=dict(headers or {}))

    @classmethod
    def stream_response(
        cls,
        chunks: AsyncIterator[bytes],
        *,
        status: int = 200,
        headers: Mapping[str, str] | None = None,
    ) -> Response:
        """分块响应。调用方负责把 ``content-type`` 写对（如 ``text/event-stream``）。"""
        return cls(status=status, body=b"", headers=dict(headers or {}), stream=chunks)
