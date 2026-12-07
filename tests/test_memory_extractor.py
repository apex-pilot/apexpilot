"""记忆自动抽取（Q-18.1）。

两条门禁断言各成一组：

1. **模型不可用时对话照常完成，``stats.dropped > 0``** —— 记忆模块挂了不能把人聊崩；
2. **同一句话抽两次不产生两条** —— ``dedupe_key`` + 值相等即判「记过了」。

其余是把「静默失效」的边界钉住：形状不对整批丢（不猜）、低置信度过滤、
后台只跑一个任务（对话越快不该抽取越多）、同步上下文调 schedule 要明确报错。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

import pytest

from apexpilot.adapters.memory import InMemoryStore
from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import (
    BaseModelProvider,
    ModelCapabilities,
    ModelChunk,
    ModelTimeoutError,
    Usage,
)
from apexpilot.kernel.memory import MemoryScope
from apexpilot.modules.memory import (
    Candidate,
    ExtractionPolicy,
    MemoryExtractor,
    MemoryService,
    rough_tokens,
)

ALICE = MemoryScope("user", "alice")


class JsonProvider(BaseModelProvider):
    """回一段固定 JSON 的假模型。``fail=True`` 时模拟供应商挂掉。"""

    def __init__(
        self,
        payload: Any,
        *,
        structured: str = "json_object",
        model_id: str = "fake/extractor",
    ) -> None:
        self.payload = payload
        self.fail = False
        self.calls = 0
        self._structured = structured
        self._model_id = model_id

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities(structured_output=self._structured)

    async def _astream(
        self, messages: tuple[Message, ...], *, tools: tuple[Any, ...], **options: Any
    ) -> Any:
        self.calls += 1
        if self.fail:
            raise ModelTimeoutError("供应商挂了")
        text = self.payload if isinstance(self.payload, str) else json.dumps(
            self.payload, ensure_ascii=False
        )
        yield ModelChunk(
            delta_text=text,
            usage=Usage(input_tokens=10, output_tokens=5),
            finish_reason="stop",
        )


def make(
    payload: Any,
    *,
    structured: str = "json_object",
    policy: Optional[ExtractionPolicy] = None,
) -> tuple[MemoryExtractor, JsonProvider, MemoryService]:
    service = MemoryService(InMemoryStore())
    provider = JsonProvider(payload, structured=structured)
    extractor = MemoryExtractor(service, provider, policy=policy, clock=lambda: 1_000.0)
    return extractor, provider, service


def facts(*items: dict[str, Any]) -> dict[str, Any]:
    return {"facts": list(items)}


# ---------------------------------------------------------------------- 落库
def test_flush_writes_candidates_and_reports_counts() -> None:
    extractor, _, service = make(
        facts(
            {"key": "user.timezone", "value": "Asia/Shanghai", "confidence": 0.9},
            {"key": "project.test_command", "value": "pytest -q"},
        )
    )

    async def run() -> Any:
        return await extractor.flush(ALICE, ["我在上海", "项目用 pytest"])

    result = asyncio.run(run())
    assert result.ok and result.candidates == 2 and len(result.written) == 2
    assert extractor.stats()["written"] == 2

    stored = service.get(ALICE, "fact", "fact:user.timezone")
    assert stored is not None and stored.value == "Asia/Shanghai"
    assert stored.meta["confidence"] == 0.9
    assert stored.meta["source"] == "extractor"


# ---------------------------------------------------------------- 门禁断言 2
def test_extracting_the_same_sentence_twice_does_not_duplicate() -> None:
    """同一句话抽两次：条目数不变，版本号也不动（幂等，不是"覆盖一遍"）。"""
    payload = facts({"key": "user.timezone", "value": "Asia/Shanghai"})
    extractor, _, service = make(payload)

    async def run() -> None:
        await extractor.flush(ALICE, ["我在上海"])
        await extractor.flush(ALICE, ["我在上海"])

    asyncio.run(run())

    items = service.items(ALICE, kind="fact")
    assert len(items) == 1
    assert items[0].version == 1  # 第一次写入即 v1；第二次没有抬版本
    assert extractor.stats()["merged"] == 1
    assert extractor.stats()["written"] == 1


def test_changed_value_supersedes_but_keeps_history() -> None:
    """新值覆盖旧值，旧值进 ``superseded`` 链——不物理删。"""
    extractor, provider, service = make(facts({"key": "user.timezone", "value": "UTC"}))

    async def run() -> None:
        await extractor.flush(ALICE, ["用 UTC"])
        provider.payload = facts({"key": "user.timezone", "value": "Asia/Shanghai"})
        await extractor.flush(ALICE, ["改用上海时区"])

    asyncio.run(run())

    entry = service.get(ALICE, "fact", "fact:user.timezone")
    assert entry is not None
    assert entry.value == "Asia/Shanghai"
    assert entry.version == 2
    history = entry.meta["superseded"]
    assert len(history) == 1
    assert history[0]["value"] == "UTC"
    assert history[0]["superseded_by"] == 2
    assert extractor.stats()["superseded"] == 1


def test_max_history_keeps_only_recent_values() -> None:
    extractor, provider, service = make(facts({"key": "k", "value": "v0"}))
    extractor = MemoryExtractor(
        service, provider, policy=ExtractionPolicy(max_history=2), clock=lambda: 1_000.0
    )

    async def run() -> None:
        await extractor.flush(ALICE, ["v0"])
        for index in range(1, 4):
            provider.payload = facts({"key": "k", "value": f"v{index}"})
            await extractor.flush(ALICE, [f"v{index}"])

    asyncio.run(run())

    entry = service.get(ALICE, "fact", "fact:k")
    assert entry is not None and entry.value == "v3"
    assert [item["value"] for item in entry.meta["superseded"]] == ["v1", "v2"]


# ---------------------------------------------------------------- 门禁断言 1
def test_model_failure_never_raises_and_counts_dropped() -> None:
    """供应商挂了：flush 返回 ok=False，异常不外抛，dropped 增长。"""
    extractor, provider, _ = make(facts({"key": "k", "value": "v"}))
    provider.fail = True

    async def run() -> Any:
        return await extractor.flush(ALICE, ["随便说点什么"])

    result = asyncio.run(run())
    assert result.ok is False
    assert result.dropped == 1
    stats = extractor.stats()
    assert stats["dropped"] == 1
    assert "ModelTimeoutError" in stats["last_error"]


def test_background_extraction_does_not_block_the_turn() -> None:
    """observe 是同步的：达阈值后只排任务，调用方立刻拿到 False/True 继续走。"""
    extractor, provider, service = make(
        facts({"key": "user.timezone", "value": "Asia/Shanghai"}),
        policy=ExtractionPolicy(every_turns=2, token_threshold=0),
    )
    provider.fail = True  # 即使抽取必然失败，observe 也不该抛

    async def run() -> tuple[bool, bool]:
        first = extractor.observe(ALICE, "我在上海")
        second = extractor.observe(ALICE, "我平时用 UTC+8")
        await extractor.drain()  # 等后台任务收尾
        return first, second

    first, second = asyncio.run(run())
    assert first is False  # 还没到阈值
    assert second is True  # 到阈值，排上了
    assert extractor.stats()["dropped"] == 1  # 失败只记在 dropped
    assert service.items(ALICE, kind="fact") == ()  # 当然也没写进去


def test_observe_merges_instead_of_queueing() -> None:
    """上一个抽取还在跑时不排队：对话越快，排队只会让抽取越多。"""
    extractor, _, _ = make(
        facts({"key": "k", "value": "v"}),
        policy=ExtractionPolicy(every_turns=1, token_threshold=0),
    )

    async def run() -> tuple[bool, bool]:
        first = extractor.observe(ALICE, "a")
        second = extractor.observe(ALICE, "b")  # 第一次还没跑完
        await extractor.drain()
        return first, second

    first, second = asyncio.run(run())
    assert first is True
    assert second is False


def test_schedule_outside_event_loop_fails_loudly() -> None:
    extractor, _, _ = make(facts())
    with pytest.raises(RuntimeError, match="事件循环"):
        extractor.schedule(ALICE, ["a"])


# ------------------------------------------------------------------ 解析边界
def test_bad_shape_rejects_the_whole_batch() -> None:
    """形状不对由 StructuredRunner 的 schema 校验拦下，**不猜**：一条都不写。"""
    extractor, _, service = make({"oops": []})

    result = asyncio.run(extractor.flush(ALICE, ["x"]))

    assert result.ok is False
    assert "StructuredOutputError" in extractor.stats()["last_error"]
    assert extractor.stats()["dropped"] >= 1
    assert service.items(ALICE, kind="fact") == ()


def test_missing_required_field_also_rejects_the_batch() -> None:
    """items 缺 required 字段（这里是 key）→ 整批拒绝，而不是只写好的那条。"""
    extractor, _, service = make(
        facts({"value": "没有 key"}, {"key": "ok.key", "value": "值"})
    )

    result = asyncio.run(extractor.flush(ALICE, ["x"]))

    assert result.ok is False
    assert result.written == ()
    assert service.items(ALICE, kind="fact") == ()


def test_loose_schema_drops_only_the_broken_items() -> None:
    """schema 宽松（没写 required）时逐条丢弃坏项，好项照常落库。"""
    loose = {
        "type": "object",
        "properties": {"facts": {"type": "array", "items": {"type": "object"}}},
        "required": ["facts"],
    }
    service = MemoryService(InMemoryStore())
    provider = JsonProvider(facts({"value": "没有 key"}, {"key": "ok.key", "value": "值"}))
    extractor = MemoryExtractor(service, provider, schema=loose)

    result = asyncio.run(extractor.flush(ALICE, ["x"]))

    assert len(result.written) == 1
    assert extractor.stats()["dropped"] == 1
    assert [item.key for item in service.items(ALICE, kind="fact")] == ["fact:ok.key"]


def test_low_confidence_is_filtered() -> None:
    extractor, _, service = make(
        facts(
            {"key": "guess", "value": "v", "confidence": 0.2},
            {"key": "sure", "value": "v", "confidence": 0.9},
        ),
        policy=ExtractionPolicy(min_confidence=0.5),
    )

    asyncio.run(extractor.flush(ALICE, ["x"]))

    keys = [item.key for item in service.items(ALICE, kind="fact")]
    assert keys == ["fact:sure"]


def test_explicit_dedupe_key_wins() -> None:
    """模型给了 dedupe_key 就用它：不同 key、同一事实也只落一条。"""
    extractor, provider, service = make(
        facts({"key": "tz", "value": "Asia/Shanghai", "dedupe_key": "user:tz"})
    )

    async def run() -> None:
        await extractor.flush(ALICE, ["我在上海"])
        provider.payload = facts(
            {"key": "timezone", "value": "Asia/Shanghai", "dedupe_key": "user:tz"}
        )
        await extractor.flush(ALICE, ["还是上海"])

    asyncio.run(run())

    items = service.items(ALICE, kind="fact")
    assert [item.key for item in items] == ["user:tz"]


# ------------------------------------------------------------------ 结构与策略
def test_policy_requires_at_least_one_trigger() -> None:
    with pytest.raises(ValueError, match="至少开一个"):
        ExtractionPolicy(every_turns=0, token_threshold=0)


def test_candidate_rejects_empty_key() -> None:
    with pytest.raises(ValueError, match="非空"):
        Candidate(key="   ", value="v")


def test_via_reports_the_actual_structured_tier() -> None:
    _, provider, _ = make(facts(), structured="json_schema")
    extractor = MemoryExtractor(MemoryService(InMemoryStore()), provider)
    assert extractor.via == "json_schema"

    _, plain, _ = make(facts(), structured="none")
    fallback = MemoryExtractor(MemoryService(InMemoryStore()), plain)
    # 模型不支持结构化时降级到提示词约束，而不是直接失败
    assert fallback.via == "none"


def test_rough_tokens_counts_chinese_by_character() -> None:
    assert rough_tokens("") == 0
    assert rough_tokens("你好世界") >= 4
    assert rough_tokens("abcdefgh") < rough_tokens("你好世界")
