"""``gateway/tool_bridge`` 的行为验证。

不连真实网络：``HttpTransport`` 是协议，测试注入会记录调用的假 transport。
这样「重试了几次」「超时传的是哪个值」「4xx 有没有重试」都能断言，
而不是靠对端行为碰运气。
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from typing import Any, Mapping

import pytest

from apexpilot.gateway.tool_bridge import (
    BridgeArgumentError,
    BridgeCredentialError,
    BridgeNetworkError,
    BridgePolicy,
    BridgePolicyError,
    BridgeResponseError,
    BridgeStatusError,
    BridgeTimeoutError,
    HttpRequest,
    HttpResponse,
    HttpToolSpec,
    ToolBridge,
)
from apexpilot.gateway.tool_bridge.credentials import StaticCredentials
from apexpilot.gateway.tool_bridge.transport import HttpTransport

HOST = "api.example.com"


def policy(**overrides: Any) -> BridgePolicy:
    base: dict[str, Any] = {
        "allowed_hosts": (HOST,),
        "allowed_methods": ("GET", "POST"),
        "max_timeout": 10.0,
        "max_retries": 2,
    }
    base.update(overrides)
    return BridgePolicy(**base)


class FakeTransport:
    """按脚本返回响应或抛异常的传输实现，并记录收到的请求。"""

    def __init__(self, *script: Any) -> None:
        self.script = list(script)
        self.requests: list[HttpRequest] = []
        self.timeouts: list[float] = []

    def send(self, request: HttpRequest, *, timeout: float) -> HttpResponse:
        self.requests.append(request)
        self.timeouts.append(timeout)
        if not self.script:
            raise AssertionError("FakeTransport 的脚本用完了——实际调用次数超出预期")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        status, body = item if isinstance(item, tuple) else (200, item)
        if isinstance(body, (dict, list)):
            return HttpResponse(status=status, body=json.dumps(body).encode())
        return HttpResponse(status=status, body=body)


def json_response(payload: Any, status: int = 200) -> tuple[int, bytes]:
    return status, json.dumps(payload).encode()


def customer_spec(**overrides: Any) -> HttpToolSpec:
    base: dict[str, Any] = {
        "tool_id": "crm.get_customer",
        "method": "GET",
        "url": f"https://{HOST}/customers/{{customer_id}}",
        "description": "按 ID 查客户",
        "parameters": {
            "customer_id": {"type": "string"},
            "expand": {"type": "string"},
        },
        "required": ("customer_id",),
        "query_params": ("expand",),
    }
    base.update(overrides)
    return HttpToolSpec(**base)


def make_bridge(transport: FakeTransport, **kwargs: Any) -> ToolBridge:
    kwargs.setdefault("policy", policy())
    kwargs.setdefault("sleep", lambda _delay: None)
    return ToolBridge(transport=transport, **kwargs)


# ---------------------------------------------------------------- 声明校验
def test_spec_rejects_parameter_without_location() -> None:
    with pytest.raises(ValueError, match="没有声明位置"):
        HttpToolSpec(
            tool_id="crm.x",
            method="GET",
            url=f"https://{HOST}/x",
            parameters={"orphan": {"type": "string"}},
        )


def test_spec_rejects_path_placeholder_missing_from_parameters() -> None:
    with pytest.raises(ValueError, match="必须在 parameters 中声明"):
        HttpToolSpec(tool_id="crm.x", method="GET", url=f"https://{HOST}/x/{{id}}", parameters={})


def test_spec_rejects_required_not_defined() -> None:
    with pytest.raises(ValueError, match="没有在 parameters 中定义"):
        HttpToolSpec(
            tool_id="crm.x",
            method="GET",
            url=f"https://{HOST}/x",
            parameters={},
            required=("ghost",),
        )


def test_spec_requires_namespaced_tool_id() -> None:
    with pytest.raises(ValueError, match="带命名空间"):
        HttpToolSpec(tool_id="nodots", method="GET", url=f"https://{HOST}/x")


def test_spec_parses_path_params_from_template() -> None:
    spec = HttpToolSpec(
        tool_id="crm.x",
        method="GET",
        url=f"https://{HOST}/a/{{one}}/b/{{two}}",
        parameters={"one": {"type": "string"}, "two": {"type": "string"}},
        required=("one", "two"),
    )

    assert spec.path_params == ("one", "two")


# ---------------------------------------------------------------- 策略
def test_empty_allowlist_rejects_everything() -> None:
    """默认拒绝：白名单为空不是「不限制」，而是「什么都不许」。"""
    bridge = ToolBridge(transport=FakeTransport(), sleep=lambda _d: None)

    with pytest.raises(BridgePolicyError, match="白名单为空"):
        bridge.register(customer_spec())


def test_host_is_matched_exactly_not_by_suffix() -> None:
    """``evil.api.example.com`` 不能因为以白名单域名结尾就放行。"""
    bridge = ToolBridge(transport=FakeTransport(), policy=policy(), sleep=lambda _d: None)

    with pytest.raises(BridgePolicyError, match="不在白名单"):
        bridge.register(customer_spec(url=f"https://evil.{HOST}/customers/{{customer_id}}"))


def test_method_must_be_allowed() -> None:
    bridge = ToolBridge(
        transport=FakeTransport(),
        policy=policy(allowed_methods=("GET",)),
        sleep=lambda _d: None,
    )

    with pytest.raises(BridgePolicyError, match="方法 POST"):
        bridge.register(customer_spec(method="POST", body_params=(), query_params=("expand",)))


def test_timeout_is_clamped_to_policy_maximum() -> None:
    bridge = make_bridge(FakeTransport(json_response({"ok": 1})), policy=policy(max_timeout=5.0))
    bridge.register(customer_spec(timeout=60.0))

    asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"}))

    assert bridge._transport.timeouts == [5.0]  # type: ignore[attr-defined]


def test_timeout_defaults_to_policy_maximum() -> None:
    bridge = make_bridge(FakeTransport(json_response({"ok": 1})), policy=policy(max_timeout=7.0))
    bridge.register(customer_spec())

    asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"}))

    assert bridge._transport.timeouts == [7.0]  # type: ignore[attr-defined]


# ---------------------------------------------------------------- 参数分发
def test_path_param_is_url_encoded_including_slash() -> None:
    """路径里的 ``/`` 必须被编码：否则 ``a/b`` 会悄悄改变 URL 结构。"""
    bridge = make_bridge(FakeTransport(json_response({"ok": 1})))
    bridge.register(customer_spec())

    asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "a/b 客户"}))

    url = bridge._transport.requests[0].url  # type: ignore[attr-defined]
    assert "/customers/a%2Fb%20%E5%AE%A2%E6%88%B7" in url


def test_query_params_are_appended() -> None:
    bridge = make_bridge(FakeTransport(json_response({"ok": 1})))
    bridge.register(customer_spec())

    asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1", "expand": "orders"}))

    assert bridge._transport.requests[0].url.endswith("?expand=orders")  # type: ignore[attr-defined]


def test_query_param_absent_when_not_passed() -> None:
    bridge = make_bridge(FakeTransport(json_response({"ok": 1})))
    bridge.register(customer_spec())

    asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"}))

    assert "?" not in bridge._transport.requests[0].url  # type: ignore[attr-defined]


def test_body_params_are_json_encoded() -> None:
    bridge = make_bridge(FakeTransport(json_response({"ok": 1})))
    bridge.register(
        HttpToolSpec(
            tool_id="crm.create",
            method="POST",
            url=f"https://{HOST}/customers",
            parameters={"name": {"type": "string"}, "age": {"type": "integer"}},
            required=("name",),
            body_params=("name", "age"),
        )
    )

    asyncio.run(bridge.ainvoke("crm.create", {"name": "张三", "age": 30}))

    request = bridge._transport.requests[0]  # type: ignore[attr-defined]
    assert json.loads(request.body or b"{}") == {"name": "张三", "age": 30}
    assert request.headers["Content-Type"] == "application/json"


def test_missing_path_param_raises_argument_error() -> None:
    bridge = make_bridge(FakeTransport(json_response({"ok": 1})))
    bridge.register(customer_spec())

    with pytest.raises(BridgeArgumentError, match="argument:"):
        asyncio.run(bridge.ainvoke("crm.get_customer", {}))


# ---------------------------------------------------------------- 凭证
def test_credentials_are_injected_as_headers() -> None:
    bridge = make_bridge(
        FakeTransport(json_response({"ok": 1})),
        credentials=StaticCredentials({"Authorization": "Bearer t"}),
    )
    bridge.register(customer_spec())

    asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"}))

    assert bridge._transport.requests[0].headers["Authorization"] == "Bearer t"  # type: ignore[attr-defined]


def test_credential_failure_has_its_own_prefix() -> None:
    class Broken:
        def headers_for(self, tool_id: str) -> Mapping[str, str]:
            raise RuntimeError("vault 连不上")

    bridge = make_bridge(FakeTransport(json_response({"ok": 1})), credentials=Broken())
    bridge.register(customer_spec())

    with pytest.raises(BridgeCredentialError, match="credential:"):
        asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"}))


# ---------------------------------------------------------------- 失败语义
def test_status_error_carries_status_code_in_prefix() -> None:
    bridge = make_bridge(FakeTransport((404, b"not found")))
    bridge.register(customer_spec())

    with pytest.raises(BridgeStatusError) as info:
        asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"}))

    assert str(info.value).startswith("http_404:")
    assert "not found" in str(info.value)


def test_timeout_has_its_own_prefix() -> None:
    # 关掉重试：这里只验前缀，重试行为另有专门用例
    bridge = make_bridge(FakeTransport(BridgeTimeoutError("超时")), policy=policy(max_retries=0))
    bridge.register(customer_spec())

    with pytest.raises(BridgeTimeoutError, match="timeout:"):
        asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"}))


def test_network_error_has_its_own_prefix() -> None:
    bridge = make_bridge(
        FakeTransport(BridgeNetworkError("连不上")), policy=policy(max_retries=0)
    )
    bridge.register(customer_spec())

    with pytest.raises(BridgeNetworkError, match="network:"):
        asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"}))


def test_non_json_response_is_response_error() -> None:
    bridge = make_bridge(FakeTransport((200, b"<html>oops</html>")))
    bridge.register(customer_spec())

    with pytest.raises(BridgeResponseError, match="response:"):
        asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"}))


def test_response_path_missing_is_response_error() -> None:
    bridge = make_bridge(FakeTransport(json_response({"other": 1})))
    bridge.register(customer_spec(response_path="data"))

    with pytest.raises(BridgeResponseError, match="data"):
        asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"}))


def test_oversized_response_is_rejected() -> None:
    bridge = make_bridge(FakeTransport((200, b"x" * 500)), policy=policy(max_response_bytes=100))
    bridge.register(customer_spec())

    with pytest.raises(BridgeResponseError, match="超过上限"):
        asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"}))


# ---------------------------------------------------------------- 重试
def test_server_error_is_retried_then_succeeds() -> None:
    transport = FakeTransport((500, b"boom"), json_response({"ok": 1}))
    bridge = make_bridge(transport)
    bridge.register(customer_spec())

    result = asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"}))

    assert result == {"ok": 1}
    assert len(transport.requests) == 2


def test_client_error_is_not_retried() -> None:
    """4xx 是请求本身有问题，重试只会再错一次。"""
    transport = FakeTransport((400, b"bad"), (400, b"bad"))
    bridge = make_bridge(transport)
    bridge.register(customer_spec())

    with pytest.raises(BridgeStatusError):
        asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"}))

    assert len(transport.requests) == 1


def test_post_is_not_retried_on_server_error() -> None:
    """POST 不重试——重复下单比失败更糟。"""
    transport = FakeTransport((500, b"boom"), (500, b"boom"))
    bridge = make_bridge(transport)
    bridge.register(
        HttpToolSpec(
            tool_id="crm.create",
            method="POST",
            url=f"https://{HOST}/customers",
            parameters={"name": {"type": "string"}},
            required=("name",),
            body_params=("name",),
        )
    )

    with pytest.raises(BridgeStatusError):
        asyncio.run(bridge.ainvoke("crm.create", {"name": "x"}))

    assert len(transport.requests) == 1


def test_network_error_is_retried_up_to_limit() -> None:
    transport = FakeTransport(
        BridgeNetworkError("e1"), BridgeNetworkError("e2"), BridgeNetworkError("e3")
    )
    bridge = make_bridge(transport, policy=policy(max_retries=2))
    bridge.register(customer_spec())

    with pytest.raises(BridgeNetworkError):
        asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"}))

    # 首次 + 2 次重试
    assert len(transport.requests) == 3


# ---------------------------------------------------------------- 观测
def test_successful_call_is_recorded() -> None:
    records: list[Any] = []
    bridge = make_bridge(FakeTransport(json_response({"ok": 1})), on_call=records.append)
    bridge.register(customer_spec())

    asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"}))

    assert len(records) == 1
    assert records[0].ok is True
    assert records[0].status == 200
    assert records[0].attempts == 1


def test_failed_call_is_recorded_with_prefixed_error() -> None:
    records: list[Any] = []
    bridge = make_bridge(FakeTransport((404, b"nope")), on_call=records.append)
    bridge.register(customer_spec())

    with pytest.raises(BridgeStatusError):
        asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"}))

    assert records[0].ok is False
    assert records[0].error is not None and records[0].error.startswith("http_404:")


def test_retried_call_records_attempt_count() -> None:
    records: list[Any] = []
    bridge = make_bridge(
        FakeTransport((500, b"boom"), json_response({"ok": 1})), on_call=records.append
    )
    bridge.register(customer_spec())

    asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"}))

    assert records[0].attempts == 2


def test_broken_observer_does_not_break_the_call() -> None:
    """观测是旁路。它自己炸了，不能让一次成功的调用变成失败。"""

    def boom(_record: Any) -> None:
        raise RuntimeError("报表系统挂了")

    bridge = make_bridge(FakeTransport(json_response({"ok": 1})), on_call=boom)
    bridge.register(customer_spec())

    assert asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"})) == {"ok": 1}


# ---------------------------------------------------------------- 响应解析
def test_response_path_extracts_subfield() -> None:
    bridge = make_bridge(FakeTransport(json_response({"data": {"id": 1}, "meta": {}})))
    bridge.register(customer_spec(response_path="data"))

    assert asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"})) == {"id": 1}


def test_response_path_supports_dotted_path() -> None:
    bridge = make_bridge(FakeTransport(json_response({"data": {"items": [1, 2]}})))
    bridge.register(customer_spec(response_path="data.items"))

    assert asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"})) == [1, 2]


def test_empty_body_returns_none() -> None:
    bridge = make_bridge(FakeTransport((204, b"")))
    bridge.register(customer_spec())

    assert asyncio.run(bridge.ainvoke("crm.get_customer", {"customer_id": "c1"})) is None


# ---------------------------------------------------------------- 与 agentkit 对接
def test_to_tool_spec_succeeds_through_tool_layer() -> None:
    bridge = make_bridge(FakeTransport(json_response({"id": "c1", "name": "张三"})))
    bridge.register(customer_spec(response_path=None))

    tool = bridge.to_tool_spec("crm.get_customer")
    result = asyncio.run(tool.ainvoke({"customer_id": "c1"}))

    assert result.ok is True
    assert result.value == {"id": "c1", "name": "张三"}
    assert result.arguments == {"customer_id": "c1"}


def test_tool_layer_converges_bridge_error_into_ok_false() -> None:
    """桥如实抛异常，工具层负责收敛——前缀必须活到 ``ToolResult.error`` 里。"""
    bridge = make_bridge(FakeTransport((404, b"missing")))
    bridge.register(customer_spec())

    tool = bridge.to_tool_spec("crm.get_customer")
    result = asyncio.run(tool.ainvoke({"customer_id": "c1"}))

    assert result.ok is False
    assert result.error is not None
    assert "http_404" in result.error


def test_tool_layer_rejects_missing_required_argument() -> None:
    bridge = make_bridge(FakeTransport())
    bridge.register(customer_spec())

    tool = bridge.to_tool_spec("crm.get_customer")
    result = asyncio.run(tool.ainvoke({}))

    assert result.ok is False
    assert "customer_id" in (result.error or "")


# ---------------------------------------------------------------- 依赖边界
def test_importing_gateway_does_not_pull_in_agentkit() -> None:
    """R3：gateway 只依赖 kernel。``to_tool_spec`` 的延迟导入必须真的延迟。"""
    code = (
        "import sys; import apexpilot.gateway.tool_bridge; "
        "print('apexpilot.agentkit' in sys.modules)"
    )
    completed = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "False"


def test_transport_protocol_is_runtime_checkable() -> None:
    assert isinstance(FakeTransport(), HttpTransport)
    assert isinstance(StaticCredentials(), HttpTransport) is False
