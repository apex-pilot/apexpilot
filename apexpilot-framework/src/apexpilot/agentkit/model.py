"""模型适配抽象：定义「一次聊天补全」的最小契约，不含任何供应商实现。

三件事在这里定死：

1. **流式与非流式只维护一套**——实现方只写 ``_astream``，``ainvoke`` 由基类聚合。
   供应商的两套接口字段常不一致（尤其是工具调用如何分片），各写一遍必然漂移。
2. **能力不支持必须报错**——模型不支持工具却收到工具列表时，静默忽略会让上层
   以为工具真的被调用了，故障点被推到很远。
3. **异常分类而非笼统抛**——上层要据此决定「裁剪上下文」「退避重试」还是「直接失败」，
   全都混成一个 ``ModelError`` 就只能一律重试。

具体的重试、退避、配额、模型路由都在网关层，不在这里：本层只描述「怎么问模型」。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import (
    Any,
    AsyncIterator,
    Iterable,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    runtime_checkable,
)

from .message import BlockKind, Message, Role, ToolCall

__all__ = (
    "ModelCapabilities",
    "Usage",
    "ModelResponse",
    "ModelChunk",
    "ModelProvider",
    "BaseModelProvider",
    "ModelError",
    "ModelCapabilityError",
    "ModelContextOverflowError",
    "ModelRateLimitedError",
    "ModelTimeoutError",
)


# -------------------------------------------------------------------------- 异常
class ModelError(Exception):
    """模型层错误基类。"""


class ModelCapabilityError(ModelError, ValueError):
    """请求超出了模型声明的能力（工具/视觉/音频/流式）。"""


class ModelContextOverflowError(ModelError):
    """超出上下文窗口。上层应据此裁剪历史或缩小输入，而不是重试。"""


class ModelRateLimitedError(ModelError):
    """被供应商限流。``retry_after`` 秒后可再试（供应商没给则为 ``None``）。"""

    def __init__(self, message: str, *, retry_after: Optional[float] = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class ModelTimeoutError(ModelError):
    """调用超时。"""


# ------------------------------------------------------------------------ 描述
@dataclass(frozen=True)
class ModelCapabilities:
    """模型能力声明。默认值取保守值，避免误以为支持。

    ``supports_streaming`` 由 ``Agent.astream`` 校验：声明 False 后用它流式跑会明确报错；
    ``Agent.run`` 不受影响——那是非流式聚合，不向调用方承诺流式输出。

    ``max_context_tokens`` **本版本不消费**（审计 2026-12-05：全包零读写）。保留而不删：
    删一个公开 dataclass 字段属不兼容变更（宿主构造时可能传它），要删得抬 ABI major；
    真要做上下文预算时再让它开始被读。
    """

    supports_tools: bool = False
    supports_streaming: bool = True
    supports_vision: bool = False
    supports_audio: bool = False
    #: 视频输入。主流协议里只有少数（Gemini 的 ``inline_data``、部分网关的``video_url``）
    #: 接受它，所以默认 False：声明支持却发不出去，不如在出站前就拒绝。
    supports_video: bool = False
    max_context_tokens: Optional[int] = None
    #: 结构化输出档位：``json_schema`` / ``json_object`` / ``none``（默认 none）。
    #: 由 ``agentkit/structured`` 读取决定降级链；供应商适配器按真实能力覆写。
    structured_output: str = "none"


@dataclass(frozen=True)
class Usage:
    """token 用量。缺字段时为 0——不得因为供应商没给用量就报错。

    ``input_tokens`` 是**输入总量**（含命中缓存的部分），这样上下文占用、命中率
    在跨供应商之间可比；各家把缓存拆在不同字段，归一在各自的适配层做。
    """

    input_tokens: int = 0
    output_tokens: int = 0
    #: 命中「提示词前缀缓存」的输入 token 数。
    #: OpenAI 及其兼容层是 ``prompt_tokens_details.cached_tokens``，
    #: DeepSeek 原生是 ``prompt_cache_hit_tokens``，Anthropic 是 ``cache_read_input_tokens``。
    #: 0 表示没命中或供应商没报（后者无法与前者区分，如实记 0）。
    cache_read_tokens: int = 0
    #: 写入缓存的新 token 数（Anthropic 的 ``cache_creation_input_tokens``）。
    #: 只有 Anthropic 报这个字段，其余供应商为 0。
    cache_write_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def cache_miss_tokens(self) -> int:
        """未命中缓存的输入 token 数（输入总量 - 命中量）。"""
        return max(self.input_tokens - self.cache_read_tokens, 0)


@dataclass(frozen=True)
class ModelChunk:
    """流式响应的一片。

    ``delta_tool_calls`` 里装的是**已聚合完整**的调用，不是供应商那种参数分片：
    把分片还原的责任放在适配层，上层就不必各自实现一遍拼接逻辑。
    """

    delta_text: str = ""
    #: 思考过程中的增量（DeepSeek-R1 / Qwen3 思考模式 / Kimi K2 等）。
    #: 与 ``delta_text`` 分开：思考内容不该出现在对话正文里，但必须在下一轮
    #: 原样回传（见 ``Message.meta["reasoning_content"]``），否则供应商直接 400。
    delta_reasoning: str = ""
    delta_tool_calls: tuple[ToolCall, ...] = ()
    usage: Optional[Usage] = None
    finish_reason: Optional[str] = None
    #: 这一片来自缓存回放而不是真实调用。观测与计量据此区分。
    cache_hit: bool = False


@dataclass(frozen=True)
class ModelResponse:
    """一次完整的模型响应。"""

    message: Message
    usage: Usage = field(default_factory=Usage)
    finish_reason: Optional[str] = None
    raw: Any = None

    def __post_init__(self) -> None:
        if self.message.role is not Role.ASSISTANT:
            raise ValueError(f"模型响应必须是 assistant 消息，当前 role={self.message.role.value}")

    @property
    def tool_calls(self) -> tuple[ToolCall, ...]:
        return self.message.tool_calls


# ---------------------------------------------------------------------- 契约
@runtime_checkable
class ModelProvider(Protocol):
    """对外约定的模型接口。实现方只要满足这个形状即可被上层使用。"""

    @property
    def model_id(self) -> str: ...

    @property
    def capabilities(self) -> ModelCapabilities: ...

    def astream(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[Any] = (),
        **options: Any,
    ) -> AsyncIterator[ModelChunk]: ...

    async def ainvoke(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[Any] = (),
        **options: Any,
    ) -> ModelResponse: ...


class BaseModelProvider(ABC):
    """实现方基类：只需写 ``_astream``，其余由这里统一。

    基类负责三件容易写漏的事：请求形状校验、能力校验、把流聚合成完整响应。
    """

    @property
    @abstractmethod
    def model_id(self) -> str:
        """模型标识（供应商 + 模型名），用于日志与计量归属。"""

    @property
    def capabilities(self) -> ModelCapabilities:
        """默认保守：不支持工具。实现方按真实能力覆写。"""
        return ModelCapabilities()

    # ------------------------------------------------------------------ 对外入口
    async def astream(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[Any] = (),
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        """流式调用。先校验再看数据，避免把非法请求发给供应商才报错。"""
        normalized = self._normalize_messages(messages)
        self._check_capabilities(normalized, tools)
        async for chunk in self._astream(normalized, tools=tuple(tools), **options):
            yield chunk

    async def ainvoke(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[Any] = (),
        **options: Any,
    ) -> ModelResponse:
        """非流式调用：由 ``astream`` 聚合而来。

        实现方可以覆写（某些供应商的非流式接口更好用），但语义必须与聚合一致——
        否则「流式与非流式结果不同」会成为长期难查的问题。
        """
        texts: list[str] = []
        reasonings: list[str] = []
        tool_calls: list[ToolCall] = []
        usage = Usage()
        finish_reason: Optional[str] = None

        async for chunk in self.astream(messages, tools=tools, **options):
            if chunk.delta_text:
                texts.append(chunk.delta_text)
            if chunk.delta_reasoning:
                reasonings.append(chunk.delta_reasoning)
            if chunk.delta_tool_calls:
                tool_calls.extend(chunk.delta_tool_calls)
            if chunk.usage is not None:
                usage = chunk.usage
            if chunk.finish_reason is not None:
                finish_reason = chunk.finish_reason

        text = "".join(texts)
        # 思考内容存进 meta：下一轮必须原样回传给供应商（见 _to_openai），
        # 丢在聚合层就等于把上游已经收到的思考内容扔了，下一轮直接 400
        meta = {"reasoning_content": "".join(reasonings)} if reasonings else {}
        return ModelResponse(
            message=Message.assistant(text if text else None, tool_calls=tool_calls, meta=meta),
            usage=usage,
            finish_reason=finish_reason,
        )

    # -------------------------------------------------------------------- 内部
    @abstractmethod
    def _astream(
        self,
        messages: tuple[Message, ...],
        *,
        tools: tuple[Any, ...],
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        """真正的供应商调用。参数已校验、消息已规范化。"""

    @staticmethod
    def _normalize_messages(messages: Iterable[Any]) -> tuple[Message, ...]:
        normalized: list[Message] = []
        for item in messages:
            if isinstance(item, Message):
                normalized.append(item)
            elif isinstance(item, Mapping):
                # 允许直接喂序列化后的结构（会话历史常以 dict 存库）
                normalized.append(Message.from_dict(item))
            else:
                raise TypeError(
                    f"messages 只能是 Message 或序列化后的映射，当前为 {type(item).__name__}"
                )
        if not normalized:
            raise ValueError("messages 不能为空")
        return tuple(normalized)

    def _check_capabilities(self, messages: Sequence[Message], tools: Sequence[Any]) -> None:
        caps = self.capabilities
        if tools and not caps.supports_tools:
            raise ModelCapabilityError(
                f"模型 {self.model_id} 未声明支持工具调用（supports_tools=False）；"
                "若确实支持，请在实现里覆写 capabilities"
            )
        for message in messages:
            for block in message.content:
                if block.kind is BlockKind.IMAGE and not caps.supports_vision:
                    raise ModelCapabilityError(
                        f"模型 {self.model_id} 未声明支持图片输入（supports_vision=False）"
                    )
                if block.kind is BlockKind.AUDIO and not caps.supports_audio:
                    raise ModelCapabilityError(
                        f"模型 {self.model_id} 未声明支持音频输入（supports_audio=False）"
                    )
                if block.kind is BlockKind.VIDEO and not caps.supports_video:
                    raise ModelCapabilityError(
                        f"模型 {self.model_id} 未声明支持视频输入（supports_video=False）"
                    )
