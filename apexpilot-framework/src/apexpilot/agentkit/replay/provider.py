"""把任意 ``BaseModelProvider`` 包成可录可放的 tape。

四条判断（规格 §2 已定死，这里落地）：

1. **主键是请求内容的哈希**（model_id + messages + 工具 schema + options），不是调用序号。
   序号键一旦错位（少调一次、多调一次）后面全错；内容哈希天然满足「同输入同结果」。
2. **replay 模式 miss 直接报错**，绝不静默打真实模型。静默降级会把「确定性测试」变成
   「偶尔联网、偶尔结果不同」却仍然绿的测试——比没有 tape 更糟。
3. **只在流完整消费完时写入**。调用方中途 ``break`` 时录下的是一段被截断的响应，
   回放它等于制造「模型总是只说半句」的假象。
4. **只录模型，不录工具结果**。工具副作用属于「工具序列对比」那一层；混进来会让 tape
   变成整个世界的录像，出问题时无法定位是模型变了还是工具变了。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from ..message import Message
from ..model import BaseModelProvider, ModelCapabilities, ModelChunk
from .errors import TapeError, TapeMissError
from .models import TapeEntry
from .store import TapeStore

__all__ = ("TapeMode", "TapeProvider", "tape_key")


class TapeMode(str, Enum):
    """三种模式，对应三个真实场景。少一个都会逼人绕开它。"""

    RECORD = "record"
    """总是打真实模型并覆盖已有 tape。"""

    REPLAY = "replay"
    """只放，miss 报错。CI 用；**不需要真实供应商**。"""

    AUTO = "auto"
    """有则放，无则录。开发期顺手录，但要知道它会让测试依赖磁盘状态。"""


def _stable(value: Any) -> Any:
    """把任意值转成**稳定**的可 JSON 化结构。

    关键在未知对象：只用类型名，不用 ``repr``/``str``。后两者会把内存地址带进哈希，
    同样的配置第二次就算不出同一个 key——症状是「什么都没改却一直 miss」，而排查方向
    会被引到「是不是请求变了」。
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Mapping):
        return {str(key): _stable(value[key]) for key in sorted(value, key=str)}
    if isinstance(value, (set, frozenset)):
        items = [_stable(item) for item in value]
        return sorted(
            items,
            key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False, default=str),
        )
    if isinstance(value, (list, tuple)):
        return [_stable(item) for item in value]
    return f"<{type(value).__module__}.{type(value).__qualname__}>"


def _tool_fingerprint(tool: Any) -> Any:
    """工具的指纹取**模型能看到的那部分**：id / 名字 / 描述 / 参数 schema。

    刻意不含 ``fn``：模型行为由 schema 决定，实现改了不影响。把实现算进 key 会让
    「修个 bug」导致全部 miss，反而丢掉真正的对比价值（同一 prompt 下模型行为变没变）。
    """
    if hasattr(tool, "parameters") and hasattr(tool, "id"):
        return {
            "id": str(getattr(tool, "id", "") or ""),
            "name": str(getattr(tool, "name", "") or ""),
            "description": str(getattr(tool, "description", "") or ""),
            "parameters": _stable(getattr(tool, "parameters", {}) or {}),
            "strict": bool(getattr(tool, "strict", True)),
        }
    if isinstance(tool, Mapping):
        return _stable(dict(tool))
    to_dict = getattr(tool, "to_dict", None)
    if callable(to_dict):
        return _stable(to_dict())
    return _stable(tool)


def tape_key(
    model_id: str,
    messages: Sequence[Message],
    *,
    tools: Sequence[Any] = (),
    options: Mapping[str, Any] | None = None,
) -> str:
    """请求内容 → 32 位十六进制哈希。

    长度取 32（128 bit）而不是 16：tape 是要长期复用的测试固件，宁可长一点也不要
    在几百条里撞一次 key——撞了的表现是「回放到别人的响应」，极难联想到哈希。
    """
    payload = {
        "model": model_id,
        "messages": [message.to_dict() for message in messages],
        "tools": [_tool_fingerprint(tool) for tool in tools],
        "options": _stable(dict(options or {})),
    }
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def _default_clock() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class TapeProvider(BaseModelProvider):
    """包住真实 provider 的 tape 层。"""

    __slots__ = (
        "_clock",
        "_hits",
        "_misses",
        "_model_id",
        "_mode",
        "_partial",
        "_recorded",
        "_store",
        "_wrapped",
    )

    def __init__(
        self,
        wrapped: BaseModelProvider | None,
        store: TapeStore,
        *,
        mode: TapeMode = TapeMode.REPLAY,
        model_id: str | None = None,
        clock: Callable[[], str] | None = None,
    ) -> None:
        if store is None or not callable(getattr(store, "get", None)):
            raise TypeError("store 必须实现 TapeStore（get / put / keys）")
        if mode is not TapeMode.REPLAY and wrapped is None:
            raise TypeError(
                f"{mode.value} 模式需要真实 provider：tapes 得有人先录出来。"
                "回放不需要它（TapeMode.REPLAY 可以传 None）"
            )

        resolved = model_id or (wrapped.model_id if wrapped is not None else "")
        if not resolved or not resolved.strip():
            raise TypeError("model_id 不能为空：它是 tape 主键的一部分，写错就会永远 miss")
        self._model_id = resolved.strip()
        self._store = store
        self._wrapped = wrapped
        self._mode = mode
        self._clock = clock if clock is not None else _default_clock
        self._hits = 0
        self._misses = 0
        self._recorded = 0
        self._partial = 0

        if wrapped is None:
            self._assert_store_has_model()

    def _assert_store_has_model(self) -> None:
        """装配期就确认「这份 tape 里确实有这个模型的记录」。

        没有这道检查，写错 model_id 或拿错文件的症状是「第一次请求才 miss」——
        而那时人已经在排另一条线了。装配期报错至少指向正确的东西。
        """
        for key in self._store.keys():
            entry = self._store.get(key)
            if entry is not None and entry.model_id == self._model_id:
                return
        raise ValueError(
            f"tape 里没有任何 model_id={self._model_id!r} 的记录（现有 {len(self._store)} 条）。"
            "检查：①model_id 是否与录制时一致；②tape 文件是否拿错"
        )

    # ------------------------------------------------------------------ 身份与能力
    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def capabilities(self) -> ModelCapabilities:
        if self._wrapped is not None:
            return self._wrapped.capabilities
        # 回放时能力校验没有意义：我们不是在调模型，只是把当时的结果放回去。
        # 真正的能力校验发生在录制那次（走的是 wrapped 的 capabilities）。
        # 这里若沿用默认的 supports_tools=False，带工具的请求会被基类直接拦掉——
        # 那不是「更安全」，而是「回放不了自己录过的东西」。
        return ModelCapabilities(
            supports_tools=True,
            supports_streaming=True,
            supports_vision=True,
            supports_audio=True,
        )

    # ------------------------------------------------------------------ 主流程
    async def astream(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[Any] = (),
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        """重写而不是只实现 ``_astream``：tape 的「是否写入」必须挂在**最外层**生成器上。

        原因很具体：``aclose()`` 只作用在调用方持有的那个生成器上；若 tape 逻辑在它的
        内层，内层只会被 asyncgen 终结器**延迟**关闭，于是「调用方中途放弃」这件事根本
        观察不到（表现是 partial 永远 0，看着像没人放弃过）。这里内联全部逻辑换确定性。
        """
        normalized = self._normalize_messages(messages)
        tool_list = tuple(tools)
        self._check_capabilities(normalized, tool_list)
        key = tape_key(self._model_id, normalized, tools=tool_list, options=options)

        if self._mode is not TapeMode.RECORD:
            entry = self._store.get(key)
            if entry is not None:
                self._hits += 1
                for chunk in entry.chunks:
                    yield chunk
                return
            self._misses += 1
            if self._mode is TapeMode.REPLAY:
                raise TapeMissError(
                    key,
                    model_id=self._model_id,
                    recorded=len(self._store),
                    preview=_preview(normalized),
                )

        if self._wrapped is None:  # pragma: no cover - 构造期已保证
            raise TapeError(f"{self._mode.value} 模式必须有真实 provider")

        chunks: list[ModelChunk] = []
        try:
            async for chunk in self._wrapped.astream(normalized, tools=tool_list, **options):
                chunks.append(chunk)
                yield chunk
        except GeneratorExit:
            # 调用方 break / aclose：**不写入**，只计数。半截 tape 比没有 tape 更难查。
            self._partial += 1
            raise

        # 走到这里 = 流被完整消费。只有这条路径写 tape。
        self._store.put(
            TapeEntry(
                key=key,
                model_id=self._model_id,
                chunks=tuple(chunks),
                created_at=self._clock(),
            )
        )
        self._recorded += 1

    async def _astream(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[Any] = (),
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        """只为满足基类的抽象方法。

        真正的入口是上面重写的 ``astream``（基类的 ``ainvoke`` 也是走 ``astream``），
        所以这里不会被调用；写成直通而不是抛异常，是为了万一将来有代码直接调它时行为
        仍然正确（宁可直接透传，也不要一个只会在运行时炸的 NotImplementedError）。
        """
        if self._wrapped is None:  # pragma: no cover - 构造期已保证
            raise TapeError(f"{self._mode.value} 模式必须有真实 provider")
        async for chunk in self._wrapped.astream(messages, tools=tools, **options):
            yield chunk

    # ------------------------------------------------------------------ 观测
    @property
    def hits(self) -> int:
        return self._hits

    @property
    def misses(self) -> int:
        return self._misses

    @property
    def recorded(self) -> int:
        return self._recorded

    @property
    def partial(self) -> int:
        """中途被放弃、因此没写进 tape 的流。

        持续大于 0 说明调用方在 ``break``：tape 会一直缺这几条，而回放时它们会 miss。
        """
        return self._partial

    def stats(self) -> dict[str, int | str]:
        return {
            "mode": self._mode.value,
            "model_id": self._model_id,
            "hits": self._hits,
            "misses": self._misses,
            "recorded": self._recorded,
            "partial": self._partial,
            "tapes": len(self._store),
        }

    def __repr__(self) -> str:
        return (
            f"TapeProvider(model={self._model_id!r}, mode={self._mode.value}, "
            f"tapes={len(self._store)}, hits={self._hits}, misses={self._misses})"
        )


def _preview(messages: Sequence[Message], limit: int = 80) -> str:
    """把请求缩成一行，塞进报错里——报错要能让人一眼看出「这是哪条请求」。"""
    if not messages:
        return ""
    last = messages[-1]
    text = last.text or ""
    if len(text) > limit:
        text = text[:limit] + "…"
    return f"role={last.role.value} text={text!r}"
