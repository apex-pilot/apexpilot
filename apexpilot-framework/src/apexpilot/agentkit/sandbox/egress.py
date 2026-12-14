"""沙箱出口网关：**能出网，但只许出到白名单**。

## 为什么需要它

:class:`~apexpilot.agentkit.sandbox.docker.DockerSandbox` 只有两个极端：

- ``network="none"`` —— 全断网。安全，但工具链里凡是要下载依赖、访问 API 的都废了；
- ``network="bridge"`` —— 全通。什么都能干，包括把宿主的内网扫一遍。

中间态才是绝大多数真实部署要的：「可以访问 registry.npmjs.org 和指定的 LLM 网关，
其余一律拒绝」。缺了这一段，使用者只有两个选择：忍受功能残缺，或自己重写整套网络管控。

## 判定语义（三条都有门禁测试守着）

1. **默认拒绝**：``allow`` 为空时，任何目标都不放行（fail-closed）。
   不是「空策略 = 不限」，而是「没声明 = 不许」——这是安全默认值的唯一正确方向。
2. **白名单放行**：命中 ``allow`` 里任一端点即放行。
3. **策略源不可用 fail-closed**：``from_mapping`` 遇到格式错误抛异常而不是忽略该条；
   DNS 解析失败一律按拒绝处理（绝不允许「解析不出来就放过」）。

## 实现形态

- :class:`EgressPolicy` —— 纯数据结构 + 判定逻辑，只用标准库、可单测；
- :class:`EgressProxy` —— 可运行的默认实现：一个最小的 HTTP ``CONNECT`` 代理，
  按 policy 判定后转发。容器只连它，它替容器决定能去哪。
- :class:`EgressGateway` —— 宿主要换成 iptables / 云安全组 / 商业代理时实现这个协议，
  不必改上面两者。

> **安全声明**：:class:`EgressProxy` 是为「装完就能用」提供的最小默认实现。
> 它按 :class:`EgressPolicy` 严格判定，但它**不是**经过安全审计的生产代理
> （不做 TLS 中间人、不做流量审计、不做速率限制）。生产环境建议换成成熟代理，
> 只把 :class:`EgressPolicy` 复用过去。
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Mapping, Protocol, runtime_checkable

__all__ = [
    "EgressDecision",
    "EgressDenied",
    "EgressEndpoint",
    "EgressGateway",
    "EgressPolicy",
    "EgressProxy",
    "EgressProxyConfig",
]

logger = logging.getLogger(__name__)

_MAX_HEADER_BYTES = 16 * 1024
_DEFAULT_CONNECT_TIMEOUT = 10.0
_DEFAULT_IDLE_TIMEOUT = 60.0


class EgressDenied(Exception):
    """目标未命中白名单。

    与 :class:`~apexpilot.agentkit.sandbox.protocol.SandboxError` 区分：
    前者是**策略拒绝**（配置问题），后者是**沙箱跑不起来**（环境问题）。
    """

    def __init__(self, host: str, port: int | None = None) -> None:
        self.host = host
        self.port = port
        target = f"{host}:{port}" if port is not None else host
        super().__init__(f"出口策略拒绝访问 {target}")


class EgressDecision(StrEnum):
    """判定结果。用枚举而不是布尔，是为了让日志与审计能直接读。"""

    ALLOW = "allow"
    DENY = "deny"


@dataclass(frozen=True)
class EgressEndpoint:
    """一个允许的出口目标。

    ``host`` 支持四种写法（按匹配顺序）：

    - ``"api.example.com"`` —— 精确匹配（大小写不敏感）
    - ``"*.example.com"`` —— 匹配子域，**也匹配裸域** ``example.com``
    - ``"10.0.0.0/8"`` / ``"2001:db8::/32"`` —— CIDR 网段
    - ``"*"`` —— 任意主机（只应在明确放行的场景用）

    ``port`` 为 ``None`` 表示任意端口；给了就必须精确相等。
    """

    host: str
    port: int | None = None

    def __post_init__(self) -> None:
        if not self.host or not self.host.strip():
            raise ValueError("EgressEndpoint.host 不能为空")
        if self.port is not None and not (0 < self.port < 65536):
            raise ValueError(f"EgressEndpoint.port 必须在 1..65535，当前 {self.port!r}")

    @property
    def is_cidr(self) -> bool:
        return "/" in self.host

    def matches(self, host: str, port: int | None = None) -> bool:
        """目标是否命中本端点。"""
        if self.port is not None and port is not None and self.port != port:
            return False
        # 端口未指定时，策略给了端口就不匹配（宁可拒绝）
        if self.port is not None and port is None:
            return False

        rule = self.host.strip().lower()
        target = host.strip().lower()

        if rule == "*":
            return True
        if self.is_cidr:
            return _cidr_matches(rule, target)
        if rule.startswith("*."):
            base = rule[2:]
            # 子域与裸域都放行：使用者写 *.example.com 时，几乎都希望
            # 访问 example.com 本身也是允许的
            return target == base or target.endswith("." + base)
        return target == rule

    def __repr__(self) -> str:
        port = "" if self.port is None else f":{self.port}"
        return f"EgressEndpoint({self.host!r}{port})"


def _cidr_matches(rule: str, target: str) -> bool:
    try:
        network = ipaddress.ip_network(rule, strict=False)
    except ValueError:
        return False
    try:
        return ipaddress.ip_address(target) in network
    except ValueError:
        return False


@dataclass(frozen=True)
class EgressPolicy:
    """出口白名单。

    :param allow: 允许的端点。**为空即全拒绝**（fail-closed）。
    :param allow_dns: 是否允许目标主机名触发 DNS 解析。关掉后只能访问 IP 字面量。
    :param default_deny: 保留位。恒为 ``True``——不提供「默认放行」的开关，
        因为那会让一次配置失误变成全网可达。
    """

    allow: tuple[EgressEndpoint, ...] = ()
    allow_dns: bool = True
    default_deny: bool = field(default=True, init=False)

    @classmethod
    def deny_all(cls) -> EgressPolicy:
        """显式表达「谁都不许」。与空策略等价，但调用处意图更清楚。"""
        return cls(allow=())

    @classmethod
    def from_mapping(cls, spec: Mapping[str, Any]) -> EgressPolicy:
        """从配置字典构造。

        格式::

            {"allow": [{"host": "api.example.com", "port": 443},
                       {"host": "*.npmjs.org"},
                       {"host": "10.0.0.0/8"}],
             "allow_dns": true}

        格式错误抛 :class:`ValueError`——**不允许静默忽略坏条目**，
        否则一条写错的白名单会变成「不知道为什么就是不通」。
        """
        raw_allow = spec.get("allow", ())
        if not isinstance(raw_allow, (list, tuple)):
            raise ValueError("EgressPolicy.allow 必须是列表")

        endpoints: list[EgressEndpoint] = []
        for idx, item in enumerate(raw_allow):
            if isinstance(item, str):
                endpoints.append(EgressEndpoint(host=item))
            elif isinstance(item, Mapping):
                host = item.get("host")
                if not isinstance(host, str) or not host.strip():
                    raise ValueError(f"EgressPolicy.allow[{idx}] 缺少合法 host")
                port = item.get("port")
                if port is not None and not isinstance(port, int):
                    raise ValueError(f"EgressPolicy.allow[{idx}].port 必须是整数")
                endpoints.append(EgressEndpoint(host=host, port=port))
            else:
                raise ValueError(
                    f"EgressPolicy.allow[{idx}] 类型不支持: {type(item).__name__}"
                )

        allow_dns = spec.get("allow_dns", True)
        if not isinstance(allow_dns, bool):
            raise ValueError("EgressPolicy.allow_dns 必须是布尔值")
        return cls(allow=tuple(endpoints), allow_dns=allow_dns)

    def allows(self, host: str, port: int | None = None) -> bool:
        """目标是否放行。**空策略恒为 False。**"""
        if not self.allow:
            return False
        if not host or not host.strip():
            return False
        if not self.allow_dns:
            # 只允许 IP 字面量：主机名一律拒绝
            try:
                ipaddress.ip_address(host.strip())
            except ValueError:
                return False
        return any(endpoint.matches(host, port) for endpoint in self.allow)

    def check(self, host: str, port: int | None = None) -> EgressDecision:
        return EgressDecision.ALLOW if self.allows(host, port) else EgressDecision.DENY

    def require(self, host: str, port: int | None = None) -> None:
        """判定并**在拒绝时抛异常**，给需要短路的调用方用。"""
        if not self.allows(host, port):
            raise EgressDenied(host, port)

    @property
    def is_empty(self) -> bool:
        return not self.allow

    def to_mapping(self) -> dict[str, Any]:
        return {
            "allow": [
                {"host": e.host, **({"port": e.port} if e.port is not None else {})}
                for e in self.allow
            ],
            "allow_dns": self.allow_dns,
        }

    def __repr__(self) -> str:
        return f"EgressPolicy(allow={len(self.allow)} 条, allow_dns={self.allow_dns})"


@runtime_checkable
class EgressGateway(Protocol):
    """宿主要自建出口管控时实现这个协议。

    契约只有一条：**``allows`` 必须 fail-closed**——判定不了就是拒绝。
    """

    name: str

    def allows(self, host: str, port: int | None = None) -> bool: ...


@dataclass(frozen=True)
class EgressProxyConfig:
    """:class:`EgressProxy` 的运行参数。"""

    host: str = "127.0.0.1"
    port: int = 0  # 0 = 由系统分配
    connect_timeout: float = _DEFAULT_CONNECT_TIMEOUT
    idle_timeout: float = _DEFAULT_IDLE_TIMEOUT
    max_connections: int = 128

    def __post_init__(self) -> None:
        if self.port < 0 or self.port > 65535:
            raise ValueError(f"EgressProxyConfig.port 非法: {self.port}")
        if self.connect_timeout <= 0 or self.idle_timeout <= 0:
            raise ValueError("EgressProxyConfig 的超时必须为正数")
        if self.max_connections <= 0:
            raise ValueError("EgressProxyConfig.max_connections 必须为正数")


class EgressProxy:
    """最小可用的 HTTP ``CONNECT`` 代理，按 :class:`EgressPolicy` 判定后转发。

    用法::

        policy = EgressPolicy.from_mapping(
            {"allow": [{"host": "api.openai.com", "port": 443}]}
        )
        proxy = EgressProxy(policy)
        await proxy.start()
        proxy.url            # 'http://127.0.0.1:52341'，喂给容器环境变量
        ...
        await proxy.stop()

    判定点只有一个：收到 ``CONNECT host:port``（或 HTTP 绝对 URI）时查 policy。
    放行则建立到目标的 TCP 隧道并双向 pump；拒绝则回 ``403`` 并断开。
    """

    def __init__(self, policy: EgressPolicy, config: EgressProxyConfig | None = None) -> None:
        self._policy = policy
        self._config = config or EgressProxyConfig()
        self._server: asyncio.AbstractServer | None = None
        self._active = 0
        self._denied = 0
        self._allowed = 0

    @property
    def policy(self) -> EgressPolicy:
        return self._policy

    @property
    def denied_count(self) -> int:
        """被拒绝的连接数。运维面板看这个判断「是不是白名单配少了」。"""
        return self._denied

    @property
    def allowed_count(self) -> int:
        return self._allowed

    @property
    def url(self) -> str:
        if self._server is None:
            raise RuntimeError("EgressProxy 尚未 start()")
        socks = self._server.sockets or ()
        if not socks:
            raise RuntimeError("EgressProxy 没有可用 socket")
        host, port = socks[0].getsockname()[:2]
        return f"http://{host}:{port}"

    async def start(self) -> str:
        self._server = await asyncio.start_server(
            self._handle, self._config.host, self._config.port
        )
        logger.info("EgressProxy 已启动: %s，白名单 %d 条", self.url, len(self._policy.allow))
        return self.url

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None

    async def __aenter__(self) -> EgressProxy:
        await self.start()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.stop()

    # ---------------------------------------------------------------- 内部

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._active >= self._config.max_connections:
            await _write_status(writer, 503, "too many connections")
            return
        self._active += 1
        try:
            await self._serve(reader, writer)
        except asyncio.TimeoutError:
            with contextlib.suppress(Exception):
                await _write_status(writer, 504, "upstream timeout")
        except Exception as exc:  # noqa: BLE001 - 代理不能因单个连接崩掉
            logger.debug("EgressProxy 连接处理异常: %s", exc)
        finally:
            self._active -= 1
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await asyncio.wait_for(
            reader.readuntil(b"\r\n\r\n"), timeout=self._config.idle_timeout
        )
        if len(head) > _MAX_HEADER_BYTES:
            await _write_status(writer, 431, "header too large")
            return
        try:
            method, target, version = _parse_request_line(head)
        except ValueError:
            await _write_status(writer, 400, "bad request")
            return

        host, port = _split_target(target, method)
        if host is None:
            await _write_status(writer, 400, "bad target")
            return

        # 唯一的判定点
        if not self._policy.allows(host, port):
            self._denied += 1
            logger.warning("EgressProxy 拒绝: %s:%s", host, port)
            await _write_status(writer, 403, f"egress denied: {host}")
            return
        self._allowed += 1

        try:
            upstream_r, upstream_w = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=self._config.connect_timeout
            )
        except (OSError, asyncio.TimeoutError):
            await _write_status(writer, 502, "upstream unreachable")
            return

        try:
            if method == "CONNECT":
                # CONNECT 的 200 **不能带 body**：这一行之后紧跟着的就是隧道里的
                # 业务字节。多发一个 body，客户端读到的第一块数据里就会混进状态文本
                # （曾经真的把 "200 " 当成上游 echo 返回给了调用方）。
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
            else:
                # 普通 HTTP 代理请求：把绝对 URI 改写成 origin-form 再转发
                rewritten = _rewrite_absolute_form(head, host, port)
                upstream_w.write(rewritten)
                await upstream_w.drain()
            await _pump(reader, writer, upstream_r, upstream_w)
        finally:
            with contextlib.suppress(Exception):
                upstream_w.close()
                await upstream_w.wait_closed()


async def _pump(
    client_r: asyncio.StreamReader,
    client_w: asyncio.StreamWriter,
    upstream_r: asyncio.StreamReader,
    upstream_w: asyncio.StreamWriter,
) -> None:
    """双向转发，任一侧关闭即结束。"""

    async def one_way(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        try:
            while True:
                chunk = await src.read(65536)
                if not chunk:
                    break
                dst.write(chunk)
                await dst.drain()
        except (OSError, asyncio.CancelledError):
            pass

    up = asyncio.create_task(one_way(client_r, upstream_w))
    down = asyncio.create_task(one_way(upstream_r, client_w))
    try:
        await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in (up, down):
            task.cancel()
        await asyncio.gather(up, down, return_exceptions=True)


def _parse_request_line(head: bytes) -> tuple[str, str, str]:
    try:
        line = head.split(b"\r\n", 1)[0].decode("latin-1")
    except UnicodeDecodeError as exc:  # pragma: no cover - latin-1 不会失败
        raise ValueError("bad request line") from exc
    parts = line.split()
    if len(parts) < 3:
        raise ValueError("bad request line")
    return parts[0].upper(), parts[1], parts[2]


def _split_target(target: str, method: str) -> tuple[str | None, int | None]:
    """从 ``host:port`` 或绝对 URI 中取出主机与端口。"""
    from urllib.parse import urlsplit

    if method == "CONNECT":
        host, _, port_s = target.rpartition(":")
        if not host:
            return None, None
        try:
            port = int(port_s)
        except ValueError:
            return None, None
        return host.strip("[]"), port

    if "://" not in target:
        return None, None
    parts = urlsplit(target)
    host = parts.hostname
    if not host:
        return None, None
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return host, port


def _rewrite_absolute_form(head: bytes, host: str, port: int) -> bytes:
    from urllib.parse import urlsplit

    line_end = head.find(b"\r\n")
    request_line = head[:line_end].decode("latin-1")
    method, target, version = request_line.split(" ", 2)
    parts = urlsplit(target)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    new_line = f"{method} {path} {version}"
    return new_line.encode("latin-1") + head[line_end:]


async def _write_status(writer: asyncio.StreamWriter, code: int, reason: str) -> None:
    body = f"{code} {reason}".encode("utf-8")
    head = (
        f"HTTP/1.1 {code} {reason}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("latin-1")
    writer.write(head + body)
    with contextlib.suppress(Exception):
        await writer.drain()
