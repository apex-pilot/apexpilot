"""唯一入口：把声明的接口变成能调用的工具。

W-1 要求「调用方只认一个入口」，所以这个类不暴露「拿到 transport 自己发」的捷径——
一旦有第二条路径，策略检查、凭证注入、错误分类都会被绕过。

调用链固定为：策略 → 参数分发 → 凭证 → 请求（含重试）→ 状态判定 → 解析 → 观测。
策略排在最前，被拒绝的请求不该产生任何出站流量。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import quote, urlencode

from .credentials import CredentialProvider
from .errors import (
    BridgeArgumentError,
    BridgeCredentialError,
    BridgeError,
    BridgeNetworkError,
    BridgeResponseError,
    BridgeStatusError,
    BridgeTimeoutError,
)
from .policy import BridgePolicy
from .spec import HttpToolSpec
from .transport import HttpRequest, HttpResponse, HttpTransport, UrllibTransport

__all__ = ("CallRecord", "ToolBridge")

#: 退避上限。再长就不如直接失败——等 30 秒的同步调用对 agent 而言已不可接受。
_MAX_BACKOFF = 5.0


@dataclass(frozen=True)
class CallRecord:
    """一次调用的事后记录，交给 ``on_call`` 做审计与计量（W-5）。"""

    tool_id: str
    ok: bool
    elapsed: float
    attempts: int
    status: int | None = None
    error: str | None = None


class ToolBridge:
    """HTTP 接口 → 工具的桥。构造、注册、调用都经过这一个对象。"""

    __slots__ = (
        "_credentials",
        "_on_call",
        "_policy",
        "_send_is_async",
        "_sleep",
        "_specs",
        "_transport",
    )

    def __init__(
        self,
        *,
        policy: BridgePolicy | None = None,
        transport: HttpTransport | None = None,
        credentials: CredentialProvider | None = None,
        on_call: Callable[[CallRecord], None] | None = None,
        sleep: Callable[[float], Any] | None = None,
    ) -> None:
        # 不传策略时用 BridgePolicy() 的默认值：白名单为空 = 全拒绝，安全的那边
        self._policy = policy if policy is not None else BridgePolicy()
        self._transport: HttpTransport = transport if transport is not None else UrllibTransport()
        self._credentials = credentials
        self._on_call = on_call
        #: 可注入的睡眠，便于测试不在退避上真等。
        self._sleep: Callable[[float], Any] = sleep if sleep is not None else asyncio.sleep
        self._specs: dict[str, HttpToolSpec] = {}
        # 同步 transport（urllib）必须丢线程池，否则会阻塞整个事件循环。
        send = getattr(self._transport, "send", None)
        self._send_is_async = inspect.iscoroutinefunction(send)

    # ------------------------------------------------------------------ 注册
    def register(self, spec: HttpToolSpec) -> HttpToolSpec:
        """注册一个接口。策略不允许的接口**注册时就失败**，不等到第一次调用。

        早失败的收益：配置错误在启动阶段暴露，而不是在用户面前变成一次失败对话。
        """
        if spec.tool_id in self._specs:
            raise ValueError(f"工具 {spec.tool_id!r} 已注册，不能重复注册（要改请先 unregister）")
        self._policy.check(tool_id=spec.tool_id, method=spec.method, url=spec.url)
        self._specs[spec.tool_id] = spec
        return spec

    def register_all(self, specs: list[HttpToolSpec] | tuple[HttpToolSpec, ...]) -> None:
        for spec in specs:
            self.register(spec)

    def unregister(self, tool_id: str) -> None:
        if tool_id not in self._specs:
            raise KeyError(f"工具 {tool_id!r} 未注册")
        del self._specs[tool_id]

    def specs(self) -> tuple[HttpToolSpec, ...]:
        return tuple(self._specs.values())

    def spec(self, tool_id: str) -> HttpToolSpec:
        found = self._specs.get(tool_id)
        if found is None:
            raise BridgeArgumentError("工具未注册", tool_id=tool_id)
        return found

    def __contains__(self, tool_id: object) -> bool:
        return isinstance(tool_id, str) and tool_id in self._specs

    def __len__(self) -> int:
        return len(self._specs)

    # ------------------------------------------------------------------ 调用
    async def ainvoke(self, tool_id: str, arguments: Mapping[str, Any]) -> Any:
        """调用一个接口，返回解析后的结果；失败抛 :class:`BridgeError` 子类。

        异常在这里抛出而不是收敛成 ``ok=False``——收敛是 ``agentkit.ToolSpec`` 的职责。
        桥保持「如实报错」，调用方（工具层）负责把它翻译成模型能读的结果。
        """
        spec = self._specs.get(tool_id)
        if spec is None:
            raise BridgeArgumentError("工具未注册", tool_id=tool_id)

        started = time.perf_counter()
        attempts = 0
        status: int | None = None
        failure: str | None = None
        try:
            # 1. 策略：注册时查过一次，这里再查——spec 可能是在注册后被换掉的
            self._policy.check(tool_id=tool_id, method=spec.method, url=spec.url)
            # 2+3. 参数分发与凭证注入
            request = self._build_request(spec, arguments)
            # 4. 发送（超时 + 重试）
            timeout = self._policy.effective_timeout(spec.timeout)
            response, attempts = await self._send(spec, request, timeout)
            status = response.status
            # 5. 状态判定
            if not 200 <= status < 300:
                raise BridgeStatusError(status, self._status_hint(response), tool_id=tool_id)
            # 6. 解析
            return self._parse(spec, response)
        except BridgeError as exc:
            failure = str(exc)
            raise
        finally:
            # 7. 观测：成功失败都记，旁路失败不影响业务
            if self._on_call is not None:
                record = CallRecord(
                    tool_id=tool_id,
                    ok=failure is None,
                    elapsed=time.perf_counter() - started,
                    attempts=attempts,
                    status=status,
                    error=failure,
                )
                try:
                    self._on_call(record)
                except Exception:  # noqa: BLE001 - 观测是旁路，不能反过来让业务失败
                    pass

    # ------------------------------------------------------------------ 请求构造
    def _build_request(self, spec: HttpToolSpec, arguments: Mapping[str, Any]) -> HttpRequest:
        url = spec.url
        for name in spec.path_params:
            value = arguments.get(name)
            if value is None or value == "":
                raise BridgeArgumentError(
                    f"缺少路径参数 {name!r}", tool_id=spec.tool_id
                )
            # safe="" 让斜杠也被编码——路径参数里的 / 会改变 URL 结构，绝不能放过
            url = url.replace("{" + name + "}", quote(str(value), safe=""))

        query = {
            name: arguments[name]
            for name in spec.query_params
            if name in arguments and arguments[name] is not None
        }
        if query:
            separator = "&" if "?" in url else "?"
            url = f"{url}{separator}{urlencode(query, doseq=True)}"

        body_values = {
            name: arguments[name]
            for name in spec.body_params
            if name in arguments and arguments[name] is not None
        }
        body = json.dumps(body_values, ensure_ascii=False).encode("utf-8") if body_values else None

        headers: dict[str, str] = {"Accept": "application/json", **dict(spec.headers)}
        if body is not None:
            headers.setdefault("Content-Type", "application/json")

        if self._credentials is not None:
            try:
                extra = self._credentials.headers_for(spec.tool_id)
            except Exception as exc:  # noqa: BLE001 - 任何凭证实现错误都归为凭证问题
                raise BridgeCredentialError(
                    f"取凭证失败：{type(exc).__name__}: {exc}", tool_id=spec.tool_id
                ) from exc
            headers.update(dict(extra))

        return HttpRequest(method=spec.method, url=url, headers=headers, body=body)

    # ------------------------------------------------------------------ 发送与重试
    async def _send(
        self, spec: HttpToolSpec, request: HttpRequest, timeout: float
    ) -> tuple[HttpResponse, int]:
        attempts = 0
        retryable = self._policy.is_retryable(spec.method)
        while True:
            attempts += 1
            try:
                response = await self._dispatch(request, timeout)
            except (BridgeTimeoutError, BridgeNetworkError):
                if retryable and attempts <= self._policy.max_retries:
                    await self._backoff(attempts)
                    continue
                raise

            # 只重试 5xx：4xx 是请求本身有问题，重试只会再错一次
            if response.status >= 500 and retryable and attempts <= self._policy.max_retries:
                await self._backoff(attempts)
                continue
            return response, attempts

    async def _dispatch(self, request: HttpRequest, timeout: float) -> HttpResponse:
        if self._send_is_async:
            return await self._transport.send(request, timeout=timeout)
        # urllib 是同步的，直接在事件循环里调用会卡住所有并发任务
        return await asyncio.to_thread(self._transport.send, request, timeout=timeout)

    async def _backoff(self, attempt: int) -> None:
        delay = min(0.5 * (2 ** (attempt - 1)), _MAX_BACKOFF)
        result = self._sleep(delay)
        if inspect.isawaitable(result):
            await result

    # ------------------------------------------------------------------ 解析
    def _parse(self, spec: HttpToolSpec, response: HttpResponse) -> Any:
        body = response.body
        if len(body) > self._policy.max_response_bytes:
            raise BridgeResponseError(
                f"响应体 {len(body)} 字节，超过上限 {self._policy.max_response_bytes}",
                tool_id=spec.tool_id,
            )
        if not body:
            return None
        try:
            data = json.loads(body)
        except (TypeError, ValueError) as exc:
            preview = body[:200].decode("utf-8", errors="replace")
            raise BridgeResponseError(
                f"响应不是合法 JSON：{exc}；前 200 字节：{preview!r}", tool_id=spec.tool_id
            ) from exc

        if spec.response_path:
            for part in spec.response_path.split("."):
                if not isinstance(data, Mapping) or part not in data:
                    raise BridgeResponseError(
                        f"响应里没有 {spec.response_path!r}（在 {part!r} 处断了）",
                        tool_id=spec.tool_id,
                    )
                data = data[part]
        return data

    def _status_hint(self, response: HttpResponse) -> str:
        """把上游的错误说明带上——否则模型只能看到「404」，不知道是 ID 错了还是路径错了。"""
        text = response.body[:300].decode("utf-8", errors="replace").strip()
        return f"上游返回 {response.status}" + (f"：{text}" if text else "")

    # ------------------------------------------------------------------ 与 agentkit 对接
    def to_tool_spec(self, tool_id: str) -> Any:
        """产出一个 ``agentkit.ToolSpec``，可直接交给模型。

        ``agentkit`` 用延迟导入：模块级仍只依赖 ``kernel``，符合架构 R3。
        """
        from ...agentkit.tool import ToolSpec

        spec = self.spec(tool_id)

        async def call(**kwargs: Any) -> Any:
            return await self.ainvoke(tool_id, kwargs)

        return ToolSpec(
            id=spec.tool_id,
            fn=call,
            parameters=spec.parameters_schema(),
            description=spec.description or f"{spec.method} {spec.url}",
            timeout=spec.timeout,
        )

    def to_tool_specs(self) -> tuple[Any, ...]:
        return tuple(self.to_tool_spec(tool_id) for tool_id in self._specs)
