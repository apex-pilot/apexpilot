"""HTTP 传输：协议 + 标准库实现。

协议先行的理由不是「将来可能换实现」，而是**现在的测试就没法写**：要验证
「5xx 重试了几次」「超时取的是哪个值」「4xx 不重试」，真发网络请求的测试既慢
又不稳定，还会在 CI 里因为对端抖动假装通过。
"""

from __future__ import annotations

import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Mapping, Protocol, runtime_checkable

from .errors import BridgeNetworkError, BridgeTimeoutError

__all__ = ("HttpRequest", "HttpResponse", "HttpTransport", "UrllibTransport")


@dataclass(frozen=True)
class HttpRequest:
    """一次出站请求。已由桥组装完毕，传输层只负责送出去。"""

    method: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes | None = None


@dataclass(frozen=True)
class HttpResponse:
    """一次入站响应。

    非 2xx 也是正常的 ``HttpResponse``——状态码该由桥来判定并决定要不要重试，
    传输层提前抛异常的话，重试策略就没法按状态码分流了。
    """

    status: int
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)


@runtime_checkable
class HttpTransport(Protocol):
    """发送请求。真实的、可替换的能力由调用方注入。"""

    def send(self, request: HttpRequest, *, timeout: float) -> HttpResponse: ...


class UrllibTransport:
    """标准库实现。零依赖，够用即止。

    只在**没有拿到 HTTP 响应**时抛异常（连不上、超时），拿到响应就如实返回，
    哪怕状态码是 500。
    """

    def __init__(self, *, read_limit: int = 4 * 1024 * 1024) -> None:
        self._read_limit = read_limit

    def send(self, request: HttpRequest, *, timeout: float) -> HttpResponse:
        raw = urllib.request.Request(
            request.url,
            data=request.body,
            headers=dict(request.headers),
            method=request.method,
        )
        try:
            with urllib.request.urlopen(raw, timeout=timeout) as response:
                return HttpResponse(
                    status=int(response.status),
                    body=response.read(self._read_limit),
                    headers=dict(response.headers),
                )
        except urllib.error.HTTPError as exc:
            # 4xx/5xx 走这里。读 body 是为了让上游的错误说明能传给模型。
            return HttpResponse(
                status=int(exc.code),
                body=exc.read(self._read_limit),
                headers=dict(exc.headers or {}),
            )
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, TimeoutError):
                raise BridgeTimeoutError(
                    f"请求超时（{timeout}s）：{request.url}"
                ) from exc
            raise BridgeNetworkError(f"连接失败：{reason}（{request.url}）") from exc
        except TimeoutError as exc:
            raise BridgeTimeoutError(f"请求超时（{timeout}s）：{request.url}") from exc
