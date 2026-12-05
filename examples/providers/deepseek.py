"""DeepSeek 适配器 —— 宿主实现 ``ModelProvider`` 的参考样例。

**它不是 SDK 的一部分。** ``agent-run`` 的能力声明里 notDoing 写明了「不内置任何
具体供应商」，这个文件放在 examples 下，只承担两件事：给宿主看 provider 该怎么写，
以及为 ``examples/verify_agent_run.py`` 提供真机验收用的实现。

三处值得单独说明：

* **用标准库 urllib，不引入 HTTP 客户端依赖**：选哪个客户端是宿主的事。代价是
  urllib 是阻塞的，所以 SSE 读取跑在后台线程里，通过 ``asyncio.Queue`` 桥接回
  事件循环 —— 直接在线程里 ``yield`` 不成立。
* **tool_calls 是分片到达的**：真模型把 ``arguments`` 逐字符 push、同一 ``index``
  会出现多次，必须在适配层按 index 累积，最后一次性产出完整 ``ToolCall``。
  假 Provider 一次给完整对象，这个差异只有真机才暴露（``ModelChunk`` 的接口文档
  也明确要求由适配层负责还原分片）。
* **usage 要显式索取**：OpenAI 兼容协议默认不在流里带 usage，需传
  ``stream_options={"include_usage": True}``，否则 ``Usage`` 恒为 0、配额统计
  就成了摆设。
"""

from __future__ import annotations

import asyncio
import json
import threading
import urllib.request
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from typing import Any

from apexpilot.agentkit.message import BlockKind, Message, Role, ToolCall
from apexpilot.agentkit.model import BaseModelProvider, ModelCapabilities, ModelChunk, Usage

__all__ = ("DeepSeekProvider",)

#: 队列里的结束哨兵。用独立对象而不是 ``None``：正常的片不可能是 ``None``，
#: 但用哨兵能让「空流」与「流结束」在类型上分明。
_DONE = object()


class DeepSeekProvider(BaseModelProvider):
    """最小可用的 DeepSeek 适配器（流式 + 工具调用 + usage）。"""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "deepseek-flash",
        base_url: str = "https://api.deepseek.com",
        timeout: float = 180.0,
        capabilities: ModelCapabilities | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("api_key 不能为空")
        self._api_key = api_key
        self._model = model
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._capabilities = capabilities or ModelCapabilities(
            supports_tools=True,
            supports_streaming=True,
            max_context_tokens=1_048_576,
        )

    @property
    def model_id(self) -> str:
        return f"deepseek:{self._model}"

    @property
    def capabilities(self) -> ModelCapabilities:
        return self._capabilities

    # ------------------------------------------------------------------ 流式入口
    async def _astream(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[Any] = (),
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        body = self._payload(messages, tools, options)
        queue: asyncio.Queue[Any] = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def pump() -> None:
            # 阻塞式 SSE 读取整段放线程里：urllib 没有异步接口，而一次请求本来
            # 就只有一个读者，没必要为此引入异步 HTTP 依赖。
            try:
                for chunk in self._blocking_sse(body):
                    loop.call_soon_threadsafe(queue.put_nowait, chunk)
            except BaseException as exc:  # noqa: BLE001 - 原样转交消费方判断
                loop.call_soon_threadsafe(queue.put_nowait, exc)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, _DONE)

        threading.Thread(target=pump, name="deepseek-sse", daemon=True).start()
        while True:
            item = await queue.get()
            if item is _DONE:
                return
            if isinstance(item, BaseException):
                raise item
            yield item

    # ------------------------------------------------------------------ 协议细节
    def _payload(
        self,
        messages: Sequence[Message],
        tools: Sequence[Any],
        options: Mapping[str, Any],
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self._model,
            "messages": [_to_openai(message) for message in messages],
            "stream": True,
            # 不传这个，流里的 usage 恒为 0，配额统计就永远是空的
            "stream_options": {"include_usage": True},
        }
        if tools:
            body["tools"] = [
                {"type": "function", "function": _schema_of(spec)} for spec in tools
            ]
        for key in ("temperature", "max_tokens", "top_p"):
            if options.get(key) is not None:
                body[key] = options[key]
        return body

    def _blocking_sse(self, body: Mapping[str, Any]) -> Iterator[ModelChunk]:
        request = urllib.request.Request(
            f"{self._base_url}/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "authorization": f"Bearer {self._api_key}",
                "content-type": "application/json",
                "accept": "text/event-stream",
            },
            method="POST",
        )
        calls: dict[int, dict[str, str]] = {}
        usage: Usage | None = None
        finish: str | None = None

        with urllib.request.urlopen(request, timeout=self._timeout) as response:
            for raw in response:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[len("data:") :].strip()
                if payload == "[DONE]":
                    break
                try:
                    event = json.loads(payload)
                except ValueError:
                    continue
                if event.get("usage"):
                    usage = _usage_of(event["usage"])

                for choice in event.get("choices") or ():
                    delta = choice.get("delta") or {}
                    text = delta.get("content")
                    if text:
                        yield ModelChunk(delta_text=text)
                    for part in delta.get("tool_calls") or ():
                        _accumulate(calls, part)
                    if choice.get("finish_reason"):
                        finish = choice["finish_reason"]

        # 收尾片：完整调用 + usage + 结束原因合成一片发出去，减少上层需要处理的形状
        tail = ModelChunk(
            delta_tool_calls=tuple(_completed(calls)) if calls else (),
            usage=usage,
            finish_reason=finish,
        )
        if tail.delta_tool_calls or tail.usage is not None or tail.finish_reason:
            yield tail


def _to_openai(message: Message) -> dict[str, Any]:
    """``Message`` → OpenAI 兼容消息。

    只映射文本块：图片 / 音频块在这里被丢掉。这个样例不假装支持多模态——真要支持，
    得按供应商的 ``image_url`` 形状逐块转换，而不是把 url 塞进 ``content``。
    """
    text = "".join(
        block.text or "" for block in message.content if block.kind is BlockKind.TEXT
    )
    if message.role is Role.TOOL:
        return {"role": "tool", "tool_call_id": message.tool_call_id, "content": text}
    if message.tool_calls:
        return {
            "role": "assistant",
            "content": text or None,
            "tool_calls": [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(dict(call.arguments), ensure_ascii=False),
                    },
                }
                for call in message.tool_calls
            ],
        }
    return {"role": message.role.value, "content": text}


def _schema_of(spec: Any) -> dict[str, Any]:
    return spec.schema() if hasattr(spec, "schema") else dict(spec)


def _accumulate(calls: dict[int, dict[str, str]], part: Mapping[str, Any]) -> None:
    """把一片 tool_call delta 并入累积槽。

    ``id`` / ``name`` 只在首片出现，``arguments`` 逐字符追加 —— 三者都要按 index
    归位，不能靠「第一次见到就新建然后忽略后续」。
    """
    index = int(part.get("index", 0))
    slot = calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
    if part.get("id"):
        slot["id"] = str(part["id"])
    function = part.get("function") or {}
    if function.get("name"):
        slot["name"] = str(function["name"])
    if function.get("arguments"):
        slot["arguments"] += str(function["arguments"])


def _completed(calls: dict[int, dict[str, str]]) -> list[ToolCall]:
    out: list[ToolCall] = []
    for index in sorted(calls):
        slot = calls[index]
        if not slot["name"]:
            continue
        raw = slot["arguments"].strip() or "{}"
        try:
            arguments = json.loads(raw)
        except ValueError:
            # 参数不是合法 JSON：交给 tool 层的参数校验去判失败（返回 ok=False），
            # 在这里抛掉会让本轮已经发生的调用全部白做
            arguments = {"__raw_arguments__": raw}
        out.append(
            ToolCall(
                id=slot["id"] or f"call_{index}",
                name=slot["name"],
                arguments=arguments,
            )
        )
    return out


def _usage_of(raw: Mapping[str, Any]) -> Usage:
    # 供应商口径是 prompt/completion，SDK 口径是 input/output：在这里翻译，
    # 不要指望上层记住两套名字
    return Usage(
        input_tokens=int(raw.get("prompt_tokens") or 0),
        output_tokens=int(raw.get("completion_tokens") or 0),
    )
