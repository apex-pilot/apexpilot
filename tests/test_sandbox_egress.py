"""沙箱出口网关：策略判定、代理转发、Docker 接线。

重点守卫四条（与 ``docs/实施/server-to-sdk-能力迁移总览.md`` §5-1 的门禁一一对应）：

1. **未声明策略 = 全拒绝**（fail-closed），不是「空 = 不限」；
2. 命中白名单放行，未命中 403；
3. **策略源不可用 fail-closed**：格式错误抛异常、CIDR 写错按不匹配处理，
   绝不允许「解析不出来就放过」；
4. 启用 egress 但没给代理地址，构造期就报错——运行期静默退化成全通是最危险的。
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from apexpilot.agentkit.sandbox import (
    DockerSandbox,
    EgressDecision,
    EgressDenied,
    EgressEndpoint,
    EgressPolicy,
    EgressProxy,
    EgressProxyConfig,
    Enforced,
    IsolationLevel,
    Limits,
    SandboxError,
)
from apexpilot.agentkit.sandbox.egress import EgressDecision as _Decision

# --------------------------------------------------------------------- 策略判定


def test_empty_policy_denies_everything() -> None:
    """空策略必须全拒绝。这是整块能力的安全默认值。"""
    policy = EgressPolicy()
    assert policy.is_empty
    assert not policy.allows("api.example.com", 443)
    assert not policy.allows("127.0.0.1", 80)
    assert policy.check("anything", 1) is _Decision.DENY


def test_exact_host_match_is_case_insensitive() -> None:
    policy = EgressPolicy.from_mapping({"allow": [{"host": "API.Example.com", "port": 443}]})
    assert policy.allows("api.example.com", 443)
    assert policy.allows("Api.Example.COM", 443)
    # 端口不符
    assert not policy.allows("api.example.com", 80)
    # 主机不符
    assert not policy.allows("evil.example.com", 443)


def test_wildcard_matches_subdomains_and_bare_domain() -> None:
    policy = EgressPolicy.from_mapping({"allow": [{"host": "*.npmjs.org"}]})
    assert policy.allows("registry.npmjs.org")
    assert policy.allows("npmjs.org")  # 裸域也放行
    assert not policy.allows("evilnpmjs.org")  # 后缀必须带点
    assert not policy.allows("npmjs.org.evil.com")


def test_cidr_matches() -> None:
    policy = EgressPolicy.from_mapping({"allow": [{"host": "10.0.0.0/8"}]})
    assert policy.allows("10.1.2.3")
    assert not policy.allows("11.1.2.3")


def test_broken_cidr_fails_closed() -> None:
    """写错的 CIDR 必须**不匹配**，不能抛出去也不能放过。"""
    policy = EgressPolicy(allow=(EgressEndpoint(host="10.0.0.0/999"),))
    assert not policy.allows("10.1.2.3")


def test_allow_dns_false_only_allows_ip_literals() -> None:
    policy = EgressPolicy.from_mapping(
        {"allow": [{"host": "*"}], "allow_dns": False}
    )
    assert policy.allows("127.0.0.1", 80)
    assert not policy.allows("example.com", 80)


def test_require_raises_on_deny() -> None:
    policy = EgressPolicy.from_mapping({"allow": [{"host": "ok.example.com"}]})
    policy.require("ok.example.com")
    with pytest.raises(EgressDenied):
        policy.require("bad.example.com")


def test_from_mapping_rejects_malformed_entries() -> None:
    """坏条目必须抛异常——静默忽略会变成「不知道为什么就是不通」。"""
    with pytest.raises(ValueError):
        EgressPolicy.from_mapping({"allow": [{"port": 443}]})  # 缺 host
    with pytest.raises(ValueError):
        EgressPolicy.from_mapping({"allow": [{"host": "a.com", "port": "443"}]})
    with pytest.raises(ValueError):
        EgressPolicy.from_mapping({"allow": "not-a-list"})
    with pytest.raises(ValueError):
        EgressPolicy.from_mapping({"allow": [], "allow_dns": "yes"})
    with pytest.raises(ValueError):
        EgressPolicy.from_mapping({"allow": [123]})


def test_to_mapping_roundtrip() -> None:
    spec = {"allow": [{"host": "a.example.com", "port": 443}, {"host": "*.b.org"}],
            "allow_dns": True}
    policy = EgressPolicy.from_mapping(spec)
    assert policy.to_mapping() == spec
    assert EgressPolicy.from_mapping(policy.to_mapping()) == policy


def test_endpoint_validation() -> None:
    with pytest.raises(ValueError):
        EgressEndpoint(host="")
    with pytest.raises(ValueError):
        EgressEndpoint(host="a.com", port=0)
    with pytest.raises(ValueError):
        EgressEndpoint(host="a.com", port=70000)


def test_decision_enum_matches_check() -> None:
    policy = EgressPolicy.from_mapping({"allow": [{"host": "a.com"}]})
    assert policy.check("a.com") is EgressDecision.ALLOW
    assert policy.check("b.com") is EgressDecision.DENY


# --------------------------------------------------------------------- 代理转发


async def _echo_server() -> tuple[asyncio.AbstractServer, int]:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                writer.write(chunk)
                await writer.drain()
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port


def _proxy_port(proxy: EgressProxy) -> int:
    return int(proxy.url.rsplit(":", 1)[1])


async def test_proxy_allows_whitelisted_target() -> None:
    upstream, up_port = await _echo_server()
    policy = EgressPolicy.from_mapping({"allow": [{"host": "127.0.0.1", "port": up_port}]})
    proxy = EgressProxy(policy, EgressProxyConfig(host="127.0.0.1"))
    await proxy.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", _proxy_port(proxy))
        writer.write(f"CONNECT 127.0.0.1:{up_port} HTTP/1.1\r\n\r\n".encode())
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
        assert b"200" in head.split(b"\r\n")[0]

        writer.write(b"ping")
        await writer.drain()
        echoed = await asyncio.wait_for(reader.readexactly(4), timeout=5)
        assert echoed == b"ping"
        assert proxy.allowed_count == 1
        assert proxy.denied_count == 0
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
    finally:
        await proxy.stop()
        upstream.close()
        with contextlib.suppress(Exception):
            await upstream.wait_closed()


async def test_proxy_denies_unlisted_target_with_403() -> None:
    """空策略 → 任何 CONNECT 都 403，且计数可见。"""
    proxy = EgressProxy(EgressPolicy(), EgressProxyConfig(host="127.0.0.1"))
    await proxy.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", _proxy_port(proxy))
        writer.write(b"CONNECT blockme.example.com:443 HTTP/1.1\r\n\r\n")
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
        assert b"403" in head.split(b"\r\n")[0]
        assert proxy.denied_count == 1
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
    finally:
        await proxy.stop()


async def test_proxy_rejects_bad_request_line() -> None:
    proxy = EgressProxy(EgressPolicy.from_mapping({"allow": [{"host": "*"}]}),
                        EgressProxyConfig(host="127.0.0.1"))
    await proxy.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", _proxy_port(proxy))
        writer.write(b"GARBAGE\r\n\r\n")
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
        assert b"400" in head.split(b"\r\n")[0]
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
    finally:
        await proxy.stop()


async def test_proxy_url_requires_start() -> None:
    with pytest.raises(RuntimeError):
        _ = EgressProxy(EgressPolicy()).url


# --------------------------------------------------------------------- Docker 接线


def test_docker_egress_requires_proxy_url() -> None:
    """启用 egress 却没给代理地址 → 构造期报错（防止运行期静默全通）。"""
    with pytest.raises(SandboxError, match="egress_proxy_url"):
        DockerSandbox("img", egress=EgressPolicy.from_mapping({"allow": [{"host": "a.com"}]}))


def test_docker_egress_switches_network_to_bridge() -> None:
    """network 默认是 none，启用 egress 时必须自动切 bridge，否则连不到代理。"""
    box = DockerSandbox(
        "img",
        egress=EgressPolicy.from_mapping({"allow": [{"host": "a.com"}]}),
        egress_proxy_url="http://127.0.0.1:9999",
    )
    argv = box.command_for(_dummy_spec(), Limits())
    assert "--network" in argv
    assert argv[argv.index("--network") + 1] == "bridge"


def test_docker_injects_proxy_env_both_cases() -> None:
    box = DockerSandbox(
        "img",
        egress=EgressPolicy.from_mapping({"allow": [{"host": "a.com"}]}),
        egress_proxy_url="http://proxy.internal:3128",
    )
    argv = box.command_for(_dummy_spec(), Limits())
    joined = "\n".join(argv)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        assert f"{key}=http://proxy.internal:3128" in joined
    for key in ("NO_PROXY", "no_proxy"):
        assert key in joined


def test_docker_without_egress_has_no_proxy_env() -> None:
    box = DockerSandbox("img")
    argv = box.command_for(_dummy_spec(), Limits())
    assert not any("HTTP_PROXY" in a for a in argv)
    assert box.capabilities().egress_restricted is False


def test_docker_capabilities_reports_egress() -> None:
    box = DockerSandbox(
        "img",
        egress=EgressPolicy.from_mapping({"allow": [{"host": "a.com"}, {"host": "b.com"}]}),
        egress_proxy_url="http://127.0.0.1:9999",
    )
    caps = box.capabilities()
    assert caps.egress_restricted is True
    # 受限出网不等于网络隔离
    assert caps.network_isolated is False
    assert any("EgressPolicy" in n for n in caps.notes)
    assert "egress" in caps.summary()


def test_enforced_summary_has_egress_flag() -> None:
    caps = Enforced(isolation=IsolationLevel.CONTAINER, egress_restricted=True)
    assert "egress" in caps.summary()


def _dummy_spec():
    from apexpilot.agentkit import ToolSpec

    def _fn() -> str:
        return "x"

    return ToolSpec.from_function(_fn)
