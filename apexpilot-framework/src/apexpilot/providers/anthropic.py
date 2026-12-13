"""Anthropic Messages 协议的适配器 —— **零第三方依赖**。

和 ``openai_compat`` 同一层定位：适配的是**协议**，不是某一家。供应商（端点、模型、
凭证、计量归属）仍由宿主决定。

它不能靠 ``base_url`` 复用 OpenAI 适配器，因为四处结构不一样，且每一处都有坑：

1. **``system`` 是顶层字段**，不在 ``messages`` 里 —— 混进去会被端点直接拒；
2. **SSE 是命名事件**（``message_start`` / ``content_block_delta`` / ``message_delta``…），
   不是 OpenAI 那种统一的 ``choices[].delta``；
3. **``tool_use`` 的参数名是 ``input``，工具声明用 ``input_schema``**（不是 ``parameters``）；
4. **``tool_result`` 必须放在 ``user`` 消息里**，且同一轮的多个结果要**合并在同一条**
   —— 拆成多条会被判为「tool_result 前没有对应 tool_use」。

第 4 条是宿主自己写最容易错的地方：它不报错，只是模型开始胡答或者直接 400。

三条硬约束与 ``openai_compat`` 一致：这一层不重试（重试归 engine）、文本片即时下发、
``tool_use`` 参数按 content block index 拼完再合成收尾片。
"""

from __future__ import annotations

import asyncio
import json
import threading
import urllib.request
from typing import Any, AsyncIterator, Callable, Iterable, Iterator, Mapping, Sequence

from ..agentkit.message import BlockKind, ContentBlock, Message, Role, ToolCall
from ..agentkit.model import (
    BaseModelProvider,
    ModelCapabilities,
    ModelCapabilityError,
    ModelChunk,
    ModelError,
    ModelRateLimitedError,
    Usage,
)

__all__ = ("AnthropicProvider",)

#: 传输层：接收 (url, headers, 请求体)，返回 SSE 原始行。默认标准库 urllib。
Transport = Callable[[str, Mapping[str, str], Mapping[str, Any]], Iterable[Any]]

_DONE = object()

#: Anthropic 的 ``stop_reason`` → SDK 侧习惯的口径（与 OpenAI 对齐，上层只判一套）
_FINISH = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
}

#: 只要这类事件出现，本轮就不可能正常收尾
_FATAL = {
    "rate_limit_error": ModelRateLimitedError,
    "overloaded_error": ModelRateLimitedError,
}


class AnthropicProvider(BaseModelProvider):
    """Anthropic Messages（``/v1/messages``）的流式适配。

    ``max_tokens`` 在这个协议里是**必填**字段（不传直接 400），所以放在构造参数里而不是
    可选 options：漏传是配置错误，应该在装配期就定下来，而不是等第一次调用。
    """

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "claude-3-5-sonnet-latest",
        base_url: str = "https://api.anthropic.com",
        vendor: str = "anthropic",
        max_tokens: int = 4096,
        timeout: float = 180.0,
        version: str = "2023-06-01",
        capabilities: ModelCapabilities | None = None,
        transport: Transport | None = None,
    ) -> None:
        if not api_key or not str(api_key).strip():
            raise ValueError("api_key 不能为空：Anthropic 要求 x-api-key（测试请注入 transport=）")
        if not model or not str(model).strip():
            raise ValueError("model 不能为空：它就是发给端点的 model 字段")
        if int(max_tokens) < 1:
            raise ValueError(f"max_tokens 必须是正整数，当前为 {max_tokens}")
        self._api_key = str(api_key).strip()
        self._model = str(model).strip()
        self._base_url = base_url.rstrip("/")
        self._vendor = vendor or "anthropic"
        self._max_tokens = int(max_tokens)
        self._timeout = timeout
        self._version = version
        self._capabilities = capabilities or ModelCapabilities(
            supports_tools=True,
            supports_streaming=True,
        )
        self._transport = transport

    # ------------------------------------------------------------------ 属性
    @property
    def model_id(self) -> str:
        return f"{self._vendor}:{self._model}"

    @property
    def capabilities(self) -> ModelCapabilities:
        return self._capabilities

    # ------------------------------------------------------------------ 流式
    async def _astream(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[Any] = (),
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        url, headers, body = self._request(messages, tools, options)
        queue: asyncio.Queue[Any] = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def pump() -> None:
            try:
                for chunk in self._blocking_sse(url, headers, body):
                    loop.call_soon_threadsafe(queue.put_nowait, chunk)
            except BaseException as exc:  # noqa: BLE001 - 原样转交消费方判断
                loop.call_soon_threadsafe(queue.put_nowait, exc)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, _DONE)

        threading.Thread(target=pump, name="anthropic-sse", daemon=True).start()
        while True:
            item = await queue.get()
            if item is _DONE:
                return
            if isinstance(item, BaseException):
                raise item
            yield item

    # ------------------------------------------------------------------ 协议
    def _request(
        self,
        messages: Sequence[Message],
        tools: Sequence[Any],
        options: Mapping[str, Any],
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        system, converted = _to_anthropic(messages)
        # 这里同理不能写 `or`：单次调用传 0 应当被拒，而不是退回默认值
        raw_max = options.get("max_tokens")
        max_tokens = self._max_tokens if raw_max is None else int(raw_max)
        if max_tokens < 1:
            raise ValueError(f"max_tokens 必须是正整数，当前为 {raw_max}")
        body: dict[str, Any] = {
            "model": self._model,
            "max_tokens": max_tokens,
            "messages": converted,
            "stream": True,
        }
        # system 是顶层字段：塞进 messages 会被端点直接拒
        if system:
            body["system"] = system
        if tools:
            body["tools"] = [_tool_of(spec) for spec in tools]
        for key in ("temperature", "top_p"):
            if options.get(key) is not None:
                body[key] = options[key]

        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": self._version,
            "content-type": "application/json",
            "accept": "text/event-stream",
        }
        return f"{self._base_url}/v1/messages", headers, body

    def _blocking_sse(
        self,
        url: str,
        headers: Mapping[str, str],
        body: Mapping[str, Any],
    ) -> Iterator[ModelChunk]:
        tools: dict[int, dict[str, str]] = {}
        input_tokens = 0
        output_tokens = 0
        cache_read = 0
        cache_write = 0
        stop_reason: str | None = None

        for raw in self._lines(url, headers, body):
            line = (
                raw.decode("utf-8", "replace").strip()
                if isinstance(raw, bytes)
                else str(raw).strip()
            )
            if not line.startswith("data:"):
                continue
            payload = line[len("data:") :].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                event = json.loads(payload)
            except ValueError:
                continue

            kind = event.get("type")
            if kind == "error":
                # 流里的错误事件必须抛：把它当正常结束，上层会拿到半截回答还以为是成功
                error = event.get("error") or {}
                raise _error_of(
                    str(error.get("type") or "api_error"),
                    str(error.get("message") or "Anthropic 流内错误"),
                )

            if kind == "message_start":
                usage = (event.get("message") or {}).get("usage") or {}
                # Anthropic 把输入拆成三段：input_tokens 是未命中也没写缓存的读入量，
                # cache_read_input_tokens 是命中缓存、cache_creation_input_tokens 是写入缓存。
                # SDK 口径的输入总量应是三者之和——只取第一段会在长上下文（命中率高）下
                # 把上下文占用与命中率全算错。
                cache_read = int(usage.get("cache_read_input_tokens") or 0)
                cache_write = int(usage.get("cache_creation_input_tokens") or 0)
                input_tokens = int(usage.get("input_tokens") or 0) + cache_read + cache_write
            elif kind == "content_block_start":
                block = event.get("content_block") or {}
                if block.get("type") == "tool_use":
                    # 流式下这里的 input 是空对象，真正的参数靠 input_json_delta 累积
                    tools[int(event.get("index") or 0)] = {
                        "id": str(block.get("id") or ""),
                        "name": str(block.get("name") or ""),
                        "json": "",
                    }
            elif kind == "content_block_delta":
                delta = event.get("delta") or {}
                delta_type = delta.get("type")
                if delta_type == "text_delta":
                    text = delta.get("text")
                    if text:
                        yield ModelChunk(delta_text=text)
                elif delta_type == "input_json_delta":
                    index = int(event.get("index") or 0)
                    slot = tools.setdefault(index, {"id": "", "name": "", "json": ""})
                    slot["json"] += str(delta.get("partial_json") or "")
            elif kind == "message_delta":
                delta = event.get("delta") or {}
                if delta.get("stop_reason"):
                    stop_reason = str(delta["stop_reason"])
                usage = event.get("usage") or {}
                if usage.get("output_tokens") is not None:
                    output_tokens = int(usage.get("output_tokens") or 0)

        # 收尾片：完整调用 + usage + 映射后的结束原因合成一片
        yield ModelChunk(
            delta_tool_calls=tuple(_completed(tools)) if tools else (),
            usage=Usage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write,
            ),
            finish_reason=_FINISH.get(stop_reason or "", stop_reason),
        )

    def _lines(
        self,
        url: str,
        headers: Mapping[str, str],
        body: Mapping[str, Any],
    ) -> Iterable[Any]:
        """SSE 原始行。注入 ``transport`` 时完全由它决定，不碰网络。"""
        if self._transport is not None:
            # yield from：本函数是生成器函数，`return self._transport(...)`
            # 只会设置 StopIteration.value，一行都产不出来
            yield from self._transport(url, headers, body)
            return

        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers=dict(headers),
            method="POST",
        )
        response = urllib.request.urlopen(request, timeout=self._timeout)
        try:
            yield from response
        finally:
            response.close()


# ---------------------------------------------------------------------- 转换
def _image_part(block: ContentBlock) -> dict[str, Any]:
    """IMAGE → Anthropic 的 base64 source。

    Anthropic 只接受 base64 内联，或已上传到其 Files API 的图片；外部 http(s) URL
    直传会 400。所以这里明确报错，不做静默丢弃。
    """
    url = block.url or ""
    if not url.startswith("data:"):
        raise ModelCapabilityError(
            "Anthropic 只接受 base64 图片（data: URL）；外部图片需先下载或上传，"
            f"收到 {url[:60]!r}"
        )
    header, _, data = url.partition(",")
    media = header[len("data:") :].split(";")[0] or (block.mime or "image/png")
    return {"type": "image", "source": {"type": "base64", "media_type": media, "data": data}}


def _to_anthropic(messages: Sequence[Message]) -> tuple[str | None, list[dict[str, Any]]]:
    """``Message`` 序列 → ``(system, messages)``。

    Anthropic 的形状差异集中在这里：system 抽到顶层、tool_use 是 content block、
    tool_result 要放进 **user** 消息且同一轮的结果必须**合并**。
    """
    system_parts: list[str] = []
    converted: list[dict[str, Any]] = []

    for message in messages:
        text = _text_of(message)

        if message.role is Role.SYSTEM:
            if text:
                system_parts.append(text)
            continue

        if message.role is Role.TOOL:
            block = {
                "type": "tool_result",
                "tool_use_id": message.tool_call_id,
                "content": text,
            }
            # 同一轮的多个 tool_result 必须落在同一条 user 消息里；
            # 只往「纯 tool_result 的 user 消息」上追加，避免混进普通用户文本
            if converted and converted[-1]["role"] == "user" and _only_tool_results(converted[-1]):
                converted[-1]["content"].append(block)
            else:
                converted.append({"role": "user", "content": [block]})
            continue

        if message.role is Role.ASSISTANT and message.tool_calls:
            blocks: list[dict[str, Any]] = []
            if text:
                blocks.append({"type": "text", "text": text})
            for call in message.tool_calls:
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call.id,
                        "name": call.name,
                        # 注意是 input，不是 arguments
                        "input": dict(call.arguments),
                    }
                )
            converted.append({"role": "assistant", "content": blocks})
            continue

        blocks: list[dict[str, Any]] = []
        if text:
            blocks.append({"type": "text", "text": text})
        if message.role is Role.USER:
            for block in message.content:
                if block.kind is BlockKind.IMAGE:
                    blocks.append(_image_part(block))
                elif block.kind in (BlockKind.AUDIO, BlockKind.VIDEO, BlockKind.FILE):
                    raise ModelCapabilityError(
                        f"Anthropic Messages 协议不支持 {block.kind.value} 块："
                        "请先把内容转成文本或图片再发送"
                    )
        converted.append({"role": message.role.value, "content": blocks})

    return ("\n\n".join(system_parts) if system_parts else None), converted


def _text_of(message: Message) -> str:
    """只取文本块（图片由 _image_part 单独序列化）。"""
    return "".join(block.text or "" for block in message.content if block.kind is BlockKind.TEXT)


def _only_tool_results(message: Mapping[str, Any]) -> bool:
    blocks = message.get("content") or []
    return bool(blocks) and all(block.get("type") == "tool_result" for block in blocks)


def _tool_of(spec: Any) -> dict[str, Any]:
    """``ToolSpec.schema()``（OpenAI 形状）→ Anthropic 的工具声明。

    差别只有一处但足以致命：工具参数叫 ``input_schema``，不是 ``parameters``。
    """
    schema = spec.schema() if hasattr(spec, "schema") else dict(spec)
    parameters = schema.get("parameters") or {"type": "object", "properties": {}}
    return {
        "name": schema.get("name"),
        "description": schema.get("description") or "",
        "input_schema": parameters,
    }


def _error_of(kind: str, message: str) -> ModelError:
    """把流内错误分类：上层要据此决定「退避重试」还是「直接失败」。"""
    error_type = _FATAL.get(kind)
    if error_type is ModelRateLimitedError:
        # Anthropic 不给 retry_after，交给调用方按自己的退避策略决定
        return ModelRateLimitedError(message)
    return ModelError(f"{kind}: {message}")


def _completed(tools: dict[int, dict[str, str]]) -> list[ToolCall]:
    out: list[ToolCall] = []
    for index in sorted(tools):
        slot = tools[index]
        if not slot["name"]:
            continue
        raw = (slot["json"] or "").strip() or "{}"
        try:
            arguments = json.loads(raw)
        except ValueError:
            # 参数不是合法 JSON：交给 tool 层的参数校验去判失败，
            # 在这里抛掉会让本轮已经发生的调用全部白做
            arguments = {"__raw_arguments__": raw}
        out.append(
            ToolCall(
                id=slot["id"] or f"toolu_{index}",
                name=slot["name"],
                arguments=arguments,
            )
        )
    return out
