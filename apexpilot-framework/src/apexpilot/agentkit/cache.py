"""模型响应缓存。

三层分开，别混：

- **cache（本模块）**：省成本。命中就不发请求。
- **tape（``agentkit/replay``）**：保回归。记录"真实发生过什么"，回放时不走网络。
- **meter（``kernel/metering``）**：记账。命中按策略决定记不记。

所以 tape 回放时必须**关掉缓存**（否则测到的是缓存而不是真实路径）——见 :attr:`CachePolicy.enabled`。

缓存键取"宁可少命中，不可错命中"：

    hash(protocol | model_id | 规范化 messages | temperature | top_p |
         max_tokens | response_format | 工具 schema | system_prompt)

任一变化即 miss。**永不缓存**带工具的调用（工具可能有副作用）、高温采样、多模态输入。
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Mapping, Optional, Protocol, Sequence

from .message import BlockKind, Message, ToolCall
from .model import ModelCapabilities, ModelChunk, ModelProvider, ModelResponse, Usage

__all__ = (
    "CachePolicy",
    "CacheEntry",
    "CacheStats",
    "CacheStore",
    "MemoryCacheStore",
    "CachingProvider",
    "cache_key",
    "VersionedCache",
)


@dataclass(frozen=True)
class CachePolicy:
    """缓存策略。默认关闭：缓存会改变可观测行为，默认开会让排查变难。"""

    enabled: bool = False
    ttl: float = 300.0
    temperature_max: float = 0.2
    cache_tool_calls: bool = False
    billing: str = "none"
    max_entries: int = 512

    def __post_init__(self) -> None:
        if self.ttl <= 0:
            raise ValueError("ttl 必须为正（秒）")
        if self.billing not in ("none", "full"):
            raise ValueError("billing 只能是 none / full")
        if self.max_entries < 1:
            raise ValueError("max_entries 必须 >= 1")


@dataclass(frozen=True)
class CacheEntry:
    """缓存条目。``payload`` 必须是 JSON 安全结构（Redis 实现要能直接串行化）。"""

    key: str
    payload: Mapping[str, Any]
    created_at: float = 0.0
    expires_at: float = 0.0

    def expired(self, now: float) -> bool:
        return self.expires_at > 0 and now >= self.expires_at


@dataclass
class CacheStats:
    """命中率与跳过原因。试验台面板与 ``apex doctor`` 都读它。"""

    hits: int = 0
    misses: int = 0
    writes: int = 0
    skips: int = 0
    skip_reasons: dict[str, int] = field(default_factory=dict)

    def skip(self, reason: str) -> None:
        self.skips += 1
        self.skip_reasons[reason] = self.skip_reasons.get(reason, 0) + 1

    def as_dict(self) -> dict[str, Any]:
        return {
            "hits": self.hits,
            "misses": self.misses,
            "writes": self.writes,
            "skips": self.skips,
            "skip_reasons": dict(self.skip_reasons),
        }


class CacheStore(Protocol):
    """缓存后端。内存实现内置；Redis 实现走 extras。"""

    def get(self, key: str) -> Optional[CacheEntry]: ...

    def put(self, entry: CacheEntry) -> None: ...

    def delete(self, key: str) -> None: ...

    def clear(self) -> None: ...


class MemoryCacheStore:
    """进程内实现。只适用于单实例：多副本各自缓存会读到不一致的旧值。"""

    __slots__ = ("_entries", "_max_entries", "_clock")

    def __init__(
        self,
        *,
        max_entries: int = 512,
        clock: Any = time.time,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries 必须 >= 1")
        self._entries: dict[str, CacheEntry] = {}
        self._max_entries = max_entries
        self._clock = clock

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, key: str) -> Optional[CacheEntry]:
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry.expired(self._clock()):
            self._entries.pop(key, None)
            return None
        return entry

    def put(self, entry: CacheEntry) -> None:
        if len(self._entries) >= self._max_entries and entry.key not in self._entries:
            # 最旧的先走：没有 LRU 的开销，但对缓存来说够用（真 LRU 需要双向链表）
            oldest = min(self._entries, key=lambda k: self._entries[k].created_at)
            self._entries.pop(oldest, None)
        self._entries[entry.key] = entry

    def delete(self, key: str) -> None:
        self._entries.pop(key, None)

    def keys(self) -> tuple[str, ...]:
        """当前所有键（快照）。宿主按前缀批量失效时用。"""
        return tuple(self._entries)

    def clear(self) -> None:
        self._entries.clear()


# ------------------------------------------------------------------ 键与序列化
def _canonical(value: Any) -> Any:
    """把任意对象压成可稳定序列化的形状（排序键，避免字典顺序影响哈希）。"""
    if isinstance(value, Mapping):
        return {str(k): _canonical(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_canonical(item) for item in value]
    if isinstance(value, Message):
        return {
            "role": value.role.value,
            "name": value.name,
            "tool_call_id": value.tool_call_id,
            "content": [
                {"kind": block.kind.value, "text": block.text, "url": block.url, "mime": block.mime}
                for block in value.content
            ],
            "tool_calls": [
                {"id": call.id, "name": call.name, "arguments": _canonical(call.arguments)}
                for call in value.tool_calls
            ],
        }
    if isinstance(value, ToolCall):
        # 不处理 ToolCall 会掉进 repr()：字典顺序不同 → 同一份工具 schema 算出两个 key
        return {"tool_call": {"id": value.id, "name": value.name,
                              "arguments": _canonical(value.arguments)}}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


def cache_key(
    model_id: str,
    messages: Sequence[Message],
    *,
    protocol: str = "",
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    max_tokens: Optional[int] = None,
    response_format: Any = None,
    tools: Sequence[Any] = (),
    system_prompt: str = "",
) -> str:
    """算缓存键。**任何一个参与采样的参数变了就换 key**——错命中比不命中糟得多。"""
    material = {
        "protocol": protocol,
        "model_id": model_id,
        "messages": [_canonical(message) for message in messages],
        "temperature": temperature,
        "top_p": top_p,
        "max_tokens": max_tokens,
        "response_format": _canonical(response_format),
        "tools": [_canonical(tool) for tool in tools],
        "system_prompt": system_prompt,
    }
    blob = json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _tool_call_to_payload(call: ToolCall) -> dict[str, Any]:
    return {"id": call.id, "name": call.name, "arguments": dict(call.arguments)}


def _tool_call_from_payload(data: Mapping[str, Any]) -> ToolCall:
    return ToolCall(
        id=str(data.get("id", "")),
        name=str(data.get("name", "")),
        arguments=dict(data.get("arguments") or {}),
    )


def _chunk_to_payload(chunk: ModelChunk) -> dict[str, Any]:
    return {
        "delta_text": chunk.delta_text,
        "delta_tool_calls": [_tool_call_to_payload(call) for call in chunk.delta_tool_calls],
        "usage": (
            None
            if chunk.usage is None
            else {"input": chunk.usage.input_tokens, "output": chunk.usage.output_tokens}
        ),
        "finish_reason": chunk.finish_reason,
    }


def _chunk_from_payload(data: Mapping[str, Any], *, cache_hit: bool) -> ModelChunk:
    usage_raw = data.get("usage")
    usage = (
        None
        if usage_raw is None
        else Usage(
            input_tokens=int(usage_raw.get("input", 0)),
            output_tokens=int(usage_raw.get("output", 0)),
        )
    )
    return ModelChunk(
        delta_text=str(data.get("delta_text", "")),
        delta_tool_calls=tuple(
            _tool_call_from_payload(item) for item in data.get("delta_tool_calls") or ()
        ),
        usage=usage,
        finish_reason=data.get("finish_reason"),
        cache_hit=cache_hit,
    )


def _response_to_payload(response: ModelResponse) -> dict[str, Any]:
    return {
        "kind": "invoke",
        "text": response.message.text or "",
        "tool_calls": [_tool_call_to_payload(call) for call in response.tool_calls],
        "usage": {
            "input": response.usage.input_tokens,
            "output": response.usage.output_tokens,
        },
        "finish_reason": response.finish_reason,
    }


def _response_from_payload(data: Mapping[str, Any]) -> ModelResponse:
    usage_raw = data.get("usage") or {}
    return ModelResponse(
        message=Message.assistant(
            (data.get("text") or None),
            tool_calls=tuple(
                _tool_call_from_payload(item) for item in data.get("tool_calls") or ()
            ),
        ),
        usage=Usage(
            input_tokens=int(usage_raw.get("input", 0)),
            output_tokens=int(usage_raw.get("output", 0)),
        ),
        finish_reason=data.get("finish_reason"),
    )


class CachingProvider:
    """给任意 ``ModelProvider`` 包一层缓存。不改协议、不改适配器。"""

    __slots__ = ("_provider", "_store", "_policy", "_stats", "_clock")

    def __init__(
        self,
        provider: ModelProvider,
        *,
        store: Optional[CacheStore] = None,
        policy: Optional[CachePolicy] = None,
        clock: Any = time.time,
    ) -> None:
        self._provider = provider
        self._policy = policy or CachePolicy()
        # 注意不能写 ``store or MemoryCacheStore(...)``：MemoryCacheStore 定义了 __len__，
        # 空实例是**假值**，会被悄悄换成另一个空 store（缓存永远不命中）。
        self._store: CacheStore = (
            store
            if store is not None
            else MemoryCacheStore(max_entries=self._policy.max_entries)
        )
        self._stats = CacheStats()
        self._clock = clock

    # ------------------------------------------------------------------ 属性
    @property
    def model_id(self) -> str:
        return self._provider.model_id

    @property
    def capabilities(self) -> ModelCapabilities:
        return self._provider.capabilities

    @property
    def stats(self) -> CacheStats:
        return self._stats

    @property
    def policy(self) -> CachePolicy:
        return self._policy

    # ------------------------------------------------------------------ 判定
    def _skip_reason(
        self,
        messages: Sequence[Message],
        tools: Sequence[Any],
        options: Mapping[str, Any],
    ) -> str:
        """返回跳过缓存的原因；空串表示可缓存。**原因要具体**，否则命中率低时查不出所以然。"""
        if not self._policy.enabled:
            return "disabled"
        if not messages:
            return "empty_messages"
        if tools and not self._policy.cache_tool_calls:
            return "tools"
        temperature = options.get("temperature")
        if isinstance(temperature, (int, float)) and temperature > self._policy.temperature_max:
            return "temperature"
        for message in messages:
            for block in message.content:
                if block.kind is not BlockKind.TEXT:
                    return f"multimodal:{block.kind.value}"
        return ""

    def _entry(self, key: str, payload: Mapping[str, Any]) -> CacheEntry:
        now = self._clock()
        return CacheEntry(
            key=key, payload=payload, created_at=now, expires_at=now + self._policy.ttl
        )

    def _lookup(
        self, messages: Sequence[Message], tools: Sequence[Any], options: Mapping[str, Any]
    ) -> tuple[Optional[CacheEntry], str]:
        reason = self._skip_reason(messages, tools, options)
        if reason:
            self._stats.skip(reason)
            return None, ""
        key = cache_key(
            self._provider.model_id,
            messages,
            protocol=type(self._provider).__module__,
            temperature=options.get("temperature"),
            top_p=options.get("top_p"),
            max_tokens=options.get("max_tokens"),
            response_format=options.get("response_format"),
            tools=tools,
            system_prompt=str(options.get("system_prompt") or ""),
        )
        return self._store.get(key), key

    def _store_entry(self, key: str, payload: Mapping[str, Any]) -> None:
        try:
            self._store.put(self._entry(key, payload))
        except Exception:  # noqa: BLE001 - 缓存写失败绝不影响本次调用
            self._stats.skip("store_error")
            return
        self._stats.writes += 1

    # ------------------------------------------------------------------ 调用
    async def ainvoke(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[Any] = (),
        **options: Any,
    ) -> ModelResponse:
        entry, key = self._lookup(messages, tools, options)
        if entry is not None:
            self._stats.hits += 1
            return _response_from_payload(entry.payload)
        if key:
            self._stats.misses += 1
        response = await self._provider.ainvoke(messages, tools=tools, **options)
        if key:
            self._store_entry(key, _response_to_payload(response))
        return response

    async def astream(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[Any] = (),
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        entry, key = self._lookup(messages, tools, options)
        if entry is not None:
            self._stats.hits += 1
            for chunk_payload in entry.payload.get("chunks") or ():
                yield _chunk_from_payload(chunk_payload, cache_hit=True)
            return
        if key:
            self._stats.misses += 1
        collected: list[dict[str, Any]] = []
        async for chunk in self._provider.astream(messages, tools=tools, **options):
            if key and not chunk.cache_hit:
                collected.append(_chunk_to_payload(chunk))
            yield chunk
        if key and collected:
            self._store_entry(key, {"kind": "stream", "chunks": collected})


@dataclass
class _VersionedEntry:
    """一条带版本指纹的缓存：数据 + 写入时的指纹 + 写入时刻。"""

    data: Any
    fingerprint: str = ""
    stored_at: float = field(default_factory=time.monotonic)


class VersionedCache:
    """线程安全的「版本指纹 + TTL」进程内缓存。

    ## 与 ``MemoryCacheStore`` 的分工

    ``MemoryCacheStore`` 存的是**模型响应**（payload 必须 JSON 安全，要能塞进 Redis），
    TTL 到期即失效，语义是"省钱"。

    本类存的是**任意宿主对象**（深拷贝进出，调用方可以随意改），失效条件多一维：
    除了 TTL，还有**版本指纹**。它解决的是"每轮都读、但绝大多数轮次内容不变"的
    数据（用户可见技能全集、模型候选列表）：直接缓存会读到旧值，只靠 TTL 又会让
    「刚改完却要等 5 分钟」变成常态。

    ## 三重失效保障（从强到弱）

    1. **主动失效**：写库后调 :meth:`invalidate`，下一次读立刻拿新值；
    2. **指纹校验**：读之前用一条轻量聚合（``COUNT(*)`` + ``MAX(updated_at)``）算当前
       版本，与条目记录的比对——兜住"没走应用写入口"的变更（直接改库、一次性脚本、
       迁移工具、另一个进程）；
    3. **TTL 兜底**：超过 ``ttl`` 秒一律重查——兜住指纹覆盖不到的维度（比如文件内容）。

    ## 只能单进程

    进程内 dict，多 worker 各有一份：主动失效只清当前进程，其余进程靠指纹 + TTL 收敛。
    多实例部署要换共享后端（继承本类重写 ``get`` / ``put`` 即可，对外语义不变）。
    """

    __slots__ = ("_name", "_ttl", "_max_entries", "_store", "_lock")

    def __init__(self, name: str, ttl: float = 300.0, max_entries: int = 512) -> None:
        self._name = name
        self._ttl = float(ttl)
        self._max_entries = max(1, int(max_entries))
        self._store: dict[str, _VersionedEntry] = {}
        self._lock = threading.Lock()

    @property
    def name(self) -> str:
        return self._name

    @property
    def ttl(self) -> float:
        return self._ttl

    def get(self, key: str, fingerprint: Optional[str] = None) -> Any | None:
        """取未过期且指纹一致的数据（返回深拷贝）；否则 ``None``。

        :param key: 桶键（如 ``user_id`` 或 ``user_id|0``）
        :param fingerprint: 当前版本指纹；``None`` 表示只校验 TTL
        """
        if not key:
            return None
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            if time.monotonic() - entry.stored_at > self._ttl:
                self._store.pop(key, None)
                return None
            if fingerprint is not None and entry.fingerprint != fingerprint:
                # 版本变了：视为未命中。顺手删掉，避免占内存也避免下次再比一次。
                self._store.pop(key, None)
                return None
            return copy.deepcopy(entry.data)

    def put(self, key: str, data: Any, fingerprint: str = "") -> None:
        """写入缓存（深拷贝一份存起来，与调用方持有的对象解耦）。"""
        if not key:
            return
        with self._lock:
            self._store[key] = _VersionedEntry(
                data=copy.deepcopy(data), fingerprint=fingerprint
            )
            self._evict_locked()

    def invalidate(self, key: str) -> None:
        """清掉某个桶（写操作后调用）。空 key 忽略。"""
        if not key:
            return
        with self._lock:
            self._store.pop(key, None)

    def clear(self) -> None:
        """清空全部（系统级变更 / 运维 / 测试用）。"""
        with self._lock:
            self._store.clear()

    def stats(self) -> dict[str, Any]:
        """缓存统计（排障用）：条目数、未过期数、TTL。"""
        with self._lock:
            now = time.monotonic()
            fresh = sum(
                1 for e in self._store.values() if now - e.stored_at <= self._ttl
            )
            return {
                "name": self._name,
                "entries": len(self._store),
                "fresh": fresh,
                "ttl": self._ttl,
            }

    def _evict_locked(self) -> None:
        """超过上限时按写入时刻淘汰最旧的一批（简单 LRU 近似）。"""
        overflow = len(self._store) - self._max_entries
        if overflow <= 0:
            return
        ordered = sorted(self._store.items(), key=lambda kv: kv[1].stored_at)
        for key, _ in ordered[:overflow]:
            self._store.pop(key, None)

    def __repr__(self) -> str:
        return f"VersionedCache(name={self._name!r}, entries={len(self._store)}, ttl={self._ttl})"
