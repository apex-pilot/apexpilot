"""JSON-RPC 2.0 编解码。

只实现 MCP 用到的部分：请求、通知、响应、错误响应。**不实现批量**（MCP 不用），
也不实现「服务端主动请求」（本实现的工具调用是短任务，没有这一需求）。

这一层刻意不知道任何 MCP 语义——``initialize`` 和 ``tools/call`` 的区别在
:mod:`apexpilot.gateway.mcp.server`，这里是纯信封。
"""

from __future__ import annotations

import json
from typing import Any, Mapping

__all__ = (
    "ERROR_INTERNAL",
    "ERROR_INVALID_PARAMS",
    "ERROR_INVALID_REQUEST",
    "ERROR_METHOD_NOT_FOUND",
    "ERROR_PARSE",
    "JsonRpcError",
    "error_response",
    "is_notification",
    "is_request",
    "is_response",
    "parse_message",
    "response",
)

# 规范定义的错误码。前五个是 JSON-RPC 2.0 自带的，不要自创同义码。
ERROR_PARSE = -32700
ERROR_INVALID_REQUEST = -32600
ERROR_METHOD_NOT_FOUND = -32601
ERROR_INVALID_PARAMS = -32602
ERROR_INTERNAL = -32603


class JsonRpcError(Exception):
    """协议层错误：这次调用本身不成立。

    **不要用它表示工具执行失败**——那属于 ``result.isError``（业务失败）。两者
    混在一起的后果是客户端分不清该重试还是该改参数。
    """

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        self.code = code
        self.message = message
        self.data = data
        super().__init__(f"{code}: {message}")


def parse_message(raw: str | bytes) -> Mapping[str, Any]:
    """解析一条 JSON-RPC 消息，校验信封。

    :raises JsonRpcError: JSON 语法错（-32700）或信封不合法（-32600）
    """
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise JsonRpcError(ERROR_PARSE, f"消息不是合法 UTF-8：{exc}") from exc

    if not raw or not raw.strip():
        raise JsonRpcError(ERROR_INVALID_REQUEST, "空消息不是合法的 JSON-RPC 请求")

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise JsonRpcError(ERROR_PARSE, f"JSON 解析失败：{exc}") from exc

    # 批量请求是 JSON-RPC 2.0 的可选特性，MCP 不用；收到就明确拒绝，
    # 而不是当单条处理然后给出莫名其妙的响应。
    # 这个判断必须在 Mapping 之前——list 不是 Mapping，放后面永远走不到。
    if isinstance(payload, list):
        raise JsonRpcError(ERROR_INVALID_REQUEST, "不支持批量请求（MCP 不使用）")

    if not isinstance(payload, Mapping):
        raise JsonRpcError(
            ERROR_INVALID_REQUEST,
            f"JSON-RPC 消息必须是对象，当前为 {type(payload).__name__}",
        )

    if payload.get("jsonrpc") != "2.0":
        raise JsonRpcError(
            ERROR_INVALID_REQUEST,
            f'jsonrpc 字段必须是 "2.0"，当前为 {payload.get("jsonrpc")!r}',
        )

    has_method = "method" in payload
    has_result = "result" in payload
    has_error = "error" in payload
    if not has_method and not has_result and not has_error:
        raise JsonRpcError(
            ERROR_INVALID_REQUEST, "消息既没有 method，也没有 result / error"
        )
    if has_method and not isinstance(payload["method"], str):
        raise JsonRpcError(ERROR_INVALID_REQUEST, "method 必须是字符串")
    return payload


def is_request(message: Mapping[str, Any]) -> bool:
    """带 ``method`` 且带 ``id``：需要回包。"""
    return "method" in message and "id" in message


def is_notification(message: Mapping[str, Any]) -> bool:
    """带 ``method`` 但不带 ``id``：不回包。"""
    return "method" in message and "id" not in message


def is_response(message: Mapping[str, Any]) -> bool:
    """带 ``result`` 或 ``error``：是客户端对我方请求的回应。"""
    return "method" not in message and ("result" in message or "error" in message)


def response(message_id: Any, result: Mapping[str, Any]) -> dict[str, Any]:
    """成功响应。"""
    return {"jsonrpc": "2.0", "id": message_id, "result": dict(result)}


def error_response(
    message_id: Any, code: int, message: str, data: Any = None
) -> dict[str, Any]:
    """错误响应。``id`` 在无法确定时按规范传 ``None``。"""
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": message_id, "error": error}
