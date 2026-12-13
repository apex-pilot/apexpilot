"""OpenAI 兼容协议的适配器 —— **零第三方依赖**。

它适配的是**协议**，不是某一家供应商：``POST {base_url}/chat/completions``、SSE 分帧、
``tool_calls`` 按 index 分片累积、``stream_options.include_usage``。DeepSeek / 通义 /
月之暗面 / vLLM / Ollama / one-api 对外都是这套，所以一份实现覆盖一片。

这也解释了它为什么能进核心包而不违背 ``agentkit/agent-run`` 的 notDoing
（「不内置任何具体供应商」）：**供应商由宿主的 ``base_url`` + ``model`` + ``api_key``
决定**，本模块只认协议。核心 ``dependencies = []`` 也不动 —— HTTP 用标准库
``urllib``，阻塞读取放在线程里通过队列桥接回事件循环。

三条硬约束写死在这里，各对应一类线上事故：

1. **这一层不做重试**：重试归上层（engine 决定退避与放弃）。适配器自己重试会让一次
   用户请求在账本上变成多次消耗，还把供应商的真实失败率藏起来 —— 抖动要能被观测到。
2. **``stream_options={"include_usage": True}``**：不传这个，流里的 usage 恒为 0，
   配额统计就成了摆设（OpenAI 兼容端点默认不报用量）。
3. **收尾片合成**：文本片即时下发；``tool_calls`` 的参数是**逐字符** push 的，必须按
   index 拼完再合成一片发出。上层不该实现第二套拼接逻辑，否则「流式与非流式结果
   不同」会变成长期难查的问题。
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
    Usage,
)

__all__ = ("OpenAICompatibleProvider",)

#: 传输层：接收请求体，返回 SSE 原始行（``bytes`` 或 ``str``）。
#: 默认走标准库 urllib；测试与自建连接池可以注入自己的实现。
Transport = Callable[[Mapping[str, Any]], Iterable[Any]]

_DONE = object()


#: 由 ``_payload`` 自己管理的请求体键。宿主传同名键会被忽略——这几个的形状
#: 必须由适配器保证（``stream`` 恒为 True、``messages`` 已转成供应商格式），
#: 让宿主覆盖只会造出无法解析的响应。
_RESERVED_BODY_KEYS = frozenset({"model", "messages", "stream", "stream_options", "tools"})


class OpenAICompatibleProvider(BaseModelProvider):
    """OpenAI 兼容端点（``/chat/completions``）的流式适配。

    ``model_id`` 的形状是 ``<vendor>:<model>``。``vendor`` 默认 ``openai-compat`` ——
    这个默认值是刻意的：适配器**不知道**对面是谁，就如实这么报。宿主接 DeepSeek 时
    传 ``vendor="deepseek"``，计量与日志里才会显示 ``deepseek:deepseek-chat``。
    """

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gpt-4o-mini",
        base_url: str = "https://api.openai.com/v1",
        vendor: str = "openai-compat",
        timeout: float = 180.0,
        capabilities: ModelCapabilities | None = None,
        transport: Transport | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        if not api_key or not str(api_key).strip():
            raise ValueError(
                "api_key 不能为空：OpenAI 兼容端点都要凭证（测试请注入 transport= 而不是空 key）"
            )
        if not model or not str(model).strip():
            raise ValueError("model 不能为空：它就是发给端点的 model 字段")
        self._api_key = str(api_key).strip()
        self._model = str(model).strip()
        # 构造期定型：之后每次请求直接用，不再判断格式
        self._base_url = normalize_base_url(base_url)
        self._vendor = vendor or "openai-compat"
        self._timeout = timeout
        # 保守之外再保守：这个协议默认不保证视觉/音频块能被接受，
        # 声明支持却把块丢掉，会让上层以为多模态真的传过去了
        self._capabilities = capabilities or ModelCapabilities(
            supports_tools=True,
            supports_streaming=True,
        )
        self._transport = transport
        # 追加（同名覆盖）到默认头之上。Azure 这类端点用 ``api-key`` 而不是
        # ``Authorization: Bearer``，且不接受两者同时出现 —— 见 ``_headers()``
        self._headers = dict(headers or {})

    # ------------------------------------------------------------------ 属性
    @property
    def base_url(self) -> str:
        """实际使用的 base（已剥掉误填的端点路径）。排查 404 时直接看这个。"""
        return self._base_url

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
        body = self._payload(messages, tools, options)
        queue: asyncio.Queue[Any] = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def pump() -> None:
            # 阻塞式读取整段放线程：urllib 没有异步接口，而一次请求本来只有一个读者，
            # 没必要为此引入异步 HTTP 依赖。异常原样转交给消费方判断。
            try:
                for chunk in self._blocking_sse(body):
                    loop.call_soon_threadsafe(queue.put_nowait, chunk)
            except BaseException as exc:  # noqa: BLE001 - 原样转交消费方判断
                loop.call_soon_threadsafe(queue.put_nowait, exc)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, _DONE)

        threading.Thread(target=pump, name="openai-compat-sse", daemon=True).start()
        while True:
            item = await queue.get()
            if item is _DONE:
                return
            if isinstance(item, BaseException):
                raise item
            yield item

    # ------------------------------------------------------------------ 协议
    def _payload(
        self,
        messages: Sequence[Message],
        tools: Sequence[Any],
        options: Mapping[str, Any],
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [_to_openai(message) for message in messages],
            "stream": True,
            # 见模块 docstring 第 2 条
            "stream_options": {"include_usage": True},
        }
        if tools:
            payload["tools"] = [
                {"type": "function", "function": _schema_of(spec)} for spec in tools
            ]
        # 其余参数原样透传：temperature / max_tokens / top_p 这类通用参数，
        # 以及 enable_thinking / thinking_budget / search_options 这类**供应商私有**
        # 参数。后者没法在 SDK 里枚举——各家的名字和含义都不同，硬编码等于把 SDK
        # 绑死在某几家的当前版本上。宿主要传什么就传什么。
        for key, value in options.items():
            if key in _RESERVED_BODY_KEYS or value is None:
                continue
            payload[key] = value
        return payload

    def _blocking_sse(self, body: Mapping[str, Any]) -> Iterator[ModelChunk]:
        calls: dict[int, dict[str, str]] = {}
        # 已经单独产出过完整参数的调用下标。工具参数一凑齐就立刻产出，调用方
        # 可以马上执行，不必等整个响应写完 —— 对 write_file 这类大参数工具，
        # 感知延迟差别在一秒以上。
        emitted: set[int] = set()
        usage: Usage | None = None
        finish: str | None = None

        for raw in self._lines(body):
            line = (
                raw.decode("utf-8", "replace").strip()
                if isinstance(raw, bytes)
                else str(raw).strip()
            )
            if not line.startswith("data:"):
                continue
            payload = line[len("data:") :].strip()
            if payload == "[DONE]":
                break
            try:
                event = json.loads(payload)
            except ValueError:
                # 半行 / 心跳注释都不是错误：跳过继续读
                continue
            if event.get("usage"):
                usage = _usage_of(event["usage"])

            for choice in event.get("choices") or ():
                delta = choice.get("delta") or {}
                text = delta.get("content")
                thinking = delta.get("reasoning_content")
                if text or thinking:
                    yield ModelChunk(delta_text=text or "", delta_reasoning=thinking or "")
                for part in delta.get("tool_calls") or ():
                    _accumulate(calls, part)
                # 参数刚凑齐的调用立即产出。判据是真能 json.loads——分片拼接过程中
                # `{"path": "a` 这类前缀会让解析失败，正好用来区分「还差一半」和
                # 「完整了」，不需要额外的括号计数。
                for index in sorted(calls):
                    if index in emitted:
                        continue
                    slot = calls[index]
                    if not slot["name"] or not slot["arguments"].strip():
                        continue
                    try:
                        arguments = json.loads(slot["arguments"])
                    except ValueError:
                        continue
                    if not isinstance(arguments, dict):
                        continue
                    emitted.add(index)
                    yield ModelChunk(
                        delta_tool_calls=(
                            ToolCall(id=slot["id"], name=slot["name"], arguments=arguments),
                        )
                    )
                if choice.get("finish_reason"):
                    finish = choice["finish_reason"]

        # 收尾片：完整调用 + usage + 结束原因合成一片，减少上层要处理形状的数量
        tail = ModelChunk(
            delta_tool_calls=tuple(_completed({i: c for i, c in calls.items() if i not in emitted}))
            if calls
            else (),
            usage=usage,
            finish_reason=finish,
        )
        if tail.delta_tool_calls or tail.usage is not None or tail.finish_reason:
            yield tail

    def _lines(self, body: Mapping[str, Any]) -> Iterable[Any]:
        """SSE 原始行。注入 ``transport`` 时完全由它决定，不碰网络。"""
        if self._transport is not None:
            # 必须 yield from：本函数因为下面有 yield 已经是生成器函数，
            # `return self._transport(body)` 只会设置 StopIteration.value，
            # 一行都产不出来 —— 表现为「模型沉默」，而不是报错。
            yield from self._transport(body)
            return

        request = urllib.request.Request(
            f"{self._base_url}/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers=self._headers_of(),
            method="POST",
        )
        response = urllib.request.urlopen(request, timeout=self._timeout)
        try:
            yield from response
        finally:
            response.close()

    def _headers_of(self) -> dict[str, str]:
        """默认头 + 宿主附加头。

        Azure OpenAI 是一个真实的例外：它要 ``api-key`` 头，并且**不接受**
        ``Authorization: Bearer``（两者同时给会 401）。所以一旦宿主提供了 ``api-key``，
        就把默认的 Bearer 拿掉 —— 而不是“两个都发，让它自己挑”。
        """
        merged: dict[str, str] = {
            "content-type": "application/json",
            "accept": "text/event-stream",
            "authorization": f"Bearer {self._api_key}",
        }
        if "api-key" in self._headers:
            merged.pop("authorization", None)
        merged.update(self._headers)
        return merged


# ---------------------------------------------------------------------- 转换
def normalize_base_url(base_url: str) -> str:
    """去掉用户误填的端点路径，只留 base。

    本适配器会自己在 base 后面拼 ``/chat/completions``，而模型配置里常见把
    ``base_url`` 直接写成**完整端点**（``https://openrouter.ai/api/v1/chat/completions``，
    很多控制台就是这么展示的）。两者叠加变成 ``.../chat/completions/chat/completions``
    → 供应商 404。

    这个问题的表现特别容易误诊：**同一个 base_url 在宿主的「测试连接」里能通**，
    因为那一侧自己判了一次 ``endswith("/chat/completions")``；真实调用走这里
    没有判，于是「测试通过、一用就 404」。

    只剥端点、保留 ``/v1`` 这类版本段：
        https://x/api/v1/chat/completions -> https://x/api/v1
        https://x/v1/                     -> https://x/v1
    """
    normalized = base_url.rstrip("/")
    # 先匹配更长的 /chat/completions，避免被 /completions 提前截断
    for suffix in ("/chat/completions", "/completions"):
        if normalized.endswith(suffix):
            normalized = normalized[: -len(suffix)]
            break
    return (normalized or base_url).rstrip("/")


def _text_of_blocks(message: Message) -> str:
    """TEXT 与 JSON 块都按文本发出。"""
    return "".join(
        block.text or ""
        for block in message.content
        if block.kind in (BlockKind.TEXT, BlockKind.JSON)
    )


def _data_url_payload(block: ContentBlock) -> tuple[str, str]:
    """``data:<mime>;base64,<data>`` → ``(mime, data)``。"""
    url = block.url or ""
    if not url.startswith("data:"):
        raise ModelCapabilityError(
            f"{block.kind.value} 块只支持 data: URL（OpenAI 兼容协议不接受外部媒体 URL），"
            f"收到 {url[:60]!r}"
        )
    header, _, data = url.partition(",")
    mime = header[len("data:") :].split(";")[0] or (block.mime or "")
    return mime, data


def _audio_part(block: ContentBlock) -> dict[str, Any]:
    """AUDIO → ``input_audio``（OpenAI 规范形状，只接受 base64 内联）。"""
    mime, data = _data_url_payload(block)
    fmt = (mime.split("/")[-1] or "").lower() or "wav"
    return {"type": "input_audio", "input_audio": {"data": data, "format": fmt}}


def _video_part(block: ContentBlock) -> dict[str, Any]:
    """VIDEO → ``video_url``。

    非 OpenAI 标准形状（与 ``image_url`` 对称）：vLLM / 部分网关接受它，不支持的
    供应商会返回 400。能不能走到这里由 ``ModelCapabilities.supports_video`` 决定，
    默认 False。
    """
    return {"type": "video_url", "video_url": {"url": block.url}}


def _to_openai(message: Message) -> dict[str, Any]:
    """``Message`` → OpenAI 兼容消息。

    每类块要么落到请求里，要么**明确报错**。静默丢弃是这里最坏的失败方式：
    请求成功、模型答非所问，调用方看不出任何异常（历史上图片和音频都吃过这个亏）。
    """
    text = _text_of_blocks(message)
    parts: list[dict[str, Any]] = []
    for block in message.content:
        if block.kind in (BlockKind.TEXT, BlockKind.JSON):
            continue  # 已并入 text
        if block.kind is BlockKind.IMAGE:
            if block.url:
                parts.append({"type": "image_url", "image_url": {"url": block.url}})
        elif block.kind is BlockKind.AUDIO:
            parts.append(_audio_part(block))
        elif block.kind is BlockKind.VIDEO:
            parts.append(_video_part(block))
        else:  # FILE
            raise ModelCapabilityError(
                "OpenAI 兼容协议没有 file 块形状：请先把文件内容转成文本或图片再发送"
            )
    if parts:
        if text:
            parts.insert(0, {"type": "text", "text": text})
        content: Any = parts
    else:
        content = text
    if message.role is Role.TOOL:
        # tool 角色只收字符串：把 content 改成块列表在部分供应商上直接 400
        return {"role": "tool", "tool_call_id": message.tool_call_id, "content": text}
    reasoning = (message.meta or {}).get("reasoning_content")
    if message.tool_calls:
        return {
            "role": "assistant",
            "content": content or None,
            **({"reasoning_content": reasoning} if reasoning else {}),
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
    out: dict[str, Any] = {"role": message.role.value, "content": content}
    if reasoning and message.role is Role.ASSISTANT:
        out["reasoning_content"] = reasoning
    return out


def _schema_of(spec: Any) -> dict[str, Any]:
    return spec.schema() if hasattr(spec, "schema") else dict(spec)


def _accumulate(calls: dict[int, dict[str, str]], part: Mapping[str, Any]) -> None:
    """把一片 tool_call delta 并入累积槽。

    ``id`` / ``name`` 只在首片出现，``arguments`` 逐字符追加 —— 三者都要按 index
    归位，不能「第一次见到就新建然后忽略后续」。
    """
    index = int(part.get("index", 0) or 0)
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
    #
    # 缓存命中量取两个字段：OpenAI 原生与多数网关填 prompt_tokens_details.cached_tokens；
    # DeepSeek 的 OpenAI 兼容层不填该嵌套字段，只给 prompt_cache_hit_tokens。
    details = raw.get("prompt_tokens_details")
    cached = 0
    if isinstance(details, Mapping):
        cached = int(details.get("cached_tokens") or 0)
    if not cached:
        cached = int(raw.get("prompt_cache_hit_tokens") or 0)
    return Usage(
        input_tokens=int(raw.get("prompt_tokens") or 0),
        output_tokens=int(raw.get("completion_tokens") or 0),
        cache_read_tokens=cached,
    )
