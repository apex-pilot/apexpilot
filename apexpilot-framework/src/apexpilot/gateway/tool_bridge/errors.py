"""网关失败语义：每一类失败带固定前缀。

为什么不是一个 ``BridgeError`` 配不同 message：``ToolResult.error`` 是模型能看见的
唯一线索。六种情况压成一句「调用失败」，模型只能盲目重试；带上前缀，模型能判断
「策略拒绝」不该重试、「上游 500」可以再试一次，运维也能一眼分流告警。

前缀同时满足架构 W-6「错误分类不混成 500」。
"""

from __future__ import annotations

__all__ = (
    "BridgeArgumentError",
    "BridgeCredentialError",
    "BridgeError",
    "BridgeNetworkError",
    "BridgePolicyError",
    "BridgeResponseError",
    "BridgeStatusError",
    "BridgeTimeoutError",
)


class BridgeError(Exception):
    """网关错误基类。

    ``str(exc)`` 固定形如 ``policy: 主机不在白名单（工具 crm.get_customer）``——
    前缀在前、工具 id 在后，既方便模型读，也方便日志按前缀聚合。
    """

    code = "bridge"

    def __init__(self, message: str, *, tool_id: str = "") -> None:
        self.tool_id = tool_id
        text = f"{self.code}: {message}"
        if tool_id:
            text = f"{text}（工具 {tool_id}）"
        super().__init__(text)


class BridgePolicyError(BridgeError):
    """域名或方法不在白名单。重试无意义，该换工具或改配置。"""

    code = "policy"


class BridgeArgumentError(BridgeError):
    """参数分发不完整——模型少传了必填项，或参数没有声明位置。"""

    code = "argument"


class BridgeCredentialError(BridgeError):
    """取不到凭证。重试无意义，要找运维。"""

    code = "credential"


class BridgeTimeoutError(BridgeError):
    """请求超时。可以再试一次。"""

    code = "timeout"


class BridgeNetworkError(BridgeError):
    """连接失败或 DNS 解析失败。通常可重试。"""

    code = "network"


class BridgeResponseError(BridgeError):
    """响应不是预期的 JSON，或超出了大小上限。"""

    code = "response"


class BridgeStatusError(BridgeError):
    """上游返回非 2xx。

    码是动态的（``http_404`` / ``http_500``），不是类属性——把状态码写进前缀，
    模型和运维不用再解析 message 才知道发生了什么。
    """

    def __init__(self, status: int, message: str, *, tool_id: str = "") -> None:
        self.status = status
        # 实例属性优先于类属性，父类构造时读到的就是 http_<code>
        self.code = f"http_{status}"
        super().__init__(message, tool_id=tool_id)
