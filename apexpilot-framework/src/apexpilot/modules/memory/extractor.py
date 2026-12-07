"""记忆自动抽取（Q-18.1）：一次模型调用 → 结构化候选 → 合并进记忆。

三条硬约束，每条都对应一类线上事故：

1. **永不阻塞主链路**。``observe()`` 是同步方法，只做计数与"排一次后台任务"；
   抽取失败只累加 ``dropped``，绝不把异常抛回对话。用户不会因为记忆模块挂了就聊不下去。
2. **幂等**。同一句话抽两次不能变成两条记忆——同样的 ``dedupe_key`` + 同样的值
   直接判为「已经记过了」，既不新增也不抬版本号（抬了会让乐观锁白失败一次）。
3. **冲突不物理删**。新值覆盖旧值，但旧值进 ``meta["superseded"]`` 链：
   记忆的价值一半在"现在是什么"，另一半在"曾经是什么"。

抽取本身走 Q-20 的结构化输出：schema 里的 ``facts`` 由模型产出，本地校验形状，
不合格就按 ``StructuredRunner`` 的修复策略再要一次，仍不合格则丢弃这一批。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ...agentkit.message import Message
from ...agentkit.structured import (
    STRUCTURED_JSON_OBJECT,
    ResponseFormat,
    StructuredRunner,
)
from ...kernel.memory import MemoryEntry, MemoryScope
from .service import MemoryService

__all__ = (
    "Candidate",
    "ExtractResult",
    "ExtractionPolicy",
    "MemoryExtractor",
    "rough_tokens",
)

#: 抽取结果的形状。``facts`` 用数组而不是对象：数组允许"什么都没抽到"这个答案，
#: 对象形式下模型倾向于硬编一个字段出来（幻觉）。
DEFAULT_SCHEMA: Mapping[str, Any] = {
    "type": "object",
    "properties": {
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "value": {"type": "string"},
                    "text": {"type": "string"},
                    "confidence": {"type": "number"},
                    "dedupe_key": {"type": "string"},
                },
                "required": ["key", "value"],
            },
        }
    },
    "required": ["facts"],
}

DEFAULT_SYSTEM_PROMPT = """你是记忆抽取器。从对话里找出**值得长期记住的稳定事实**。

只抽这几类：用户偏好、用户身份/环境、明确的约定、项目长期约束。
不要抽：寒暄、一次性的临时状态、从上下文能随手推出来的东西、模型自己的猜测。

输出 JSON：{"facts": [{"key": "...", "value": "...", "text": "...", "confidence": 0.0-1.0}]}
- key：稳定、可复用、小写下划线，如 `user.timezone`、`project.test_command`
- value：一句话说清的事实本身
- text：可选的补充说明
- 没有值得记的就返回 {"facts": []}
"""


def rough_tokens(text: str) -> int:
    """粗估 token 数（中文按字符、英文按 4 字符 ≈ 1 token）。

    只用来判断"要不要抽一次"，不用于计费——计费有 meter。既然是门槛判断，
    估得偏大比偏小安全：多抽一次的代价远小于漏记。
    """
    if not text:
        return 0
    chinese = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    rest = len(text) - chinese
    return chinese + rest // 4 + 1


@dataclass(frozen=True)
class ExtractionPolicy:
    """什么时候抽、抽到哪、留多久。"""

    #: 每累积多少轮对话触发一次（0 = 不按轮次触发）
    every_turns: int = 6
    #: 累积多少 token 触发一次（0 = 不按 token 触发）
    token_threshold: int = 1_500
    #: 一次最多把多少轮交给模型（防一次把整段长对话塞进去）
    max_turns_per_flush: int = 20
    #: 抽出来的记忆落在哪个 kind（召回时可按它过滤）
    kind: str = "fact"
    #: 每条记忆最多保留几代旧值
    max_history: int = 5
    #: 低于该置信度的候选直接丢
    min_confidence: float = 0.0

    def __post_init__(self) -> None:
        if self.every_turns < 0 or self.token_threshold < 0:
            raise ValueError("every_turns / token_threshold 不能为负：负数应写成 0 表示不启用")
        if self.every_turns == 0 and self.token_threshold == 0:
            # 两个都关掉等于永远不自动抽——那不如别构造抽取器，静默不工作最难查
            raise ValueError("every_turns 与 token_threshold 至少开一个；只想手动触发请用 flush()")
        if self.max_turns_per_flush < 1:
            raise ValueError("max_turns_per_flush 至少为 1")
        if not self.kind or not str(self.kind).strip():
            raise ValueError("kind 不能为空：召回要靠它过滤")
        if self.max_history < 0:
            raise ValueError("max_history 不能为负")


@dataclass(frozen=True)
class Candidate:
    """一条待落库的记忆候选。"""

    key: str
    value: Any
    text: str = ""
    confidence: float = 1.0
    #: 合并依据。留空则由 ``kind:key`` 推出——同一句话抽两次必须落到同一个 key 上
    dedupe_key: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not self.key.strip():
            raise ValueError(f"Candidate.key 必须是非空字符串，当前为 {self.key!r}")
        object.__setattr__(self, "key", self.key.strip())
        if self.dedupe_key:
            object.__setattr__(self, "dedupe_key", self.dedupe_key.strip())


@dataclass(frozen=True)
class ExtractResult:
    """一次抽取的结果。``ok=False`` 时错误在 ``error`` 里，**不会**向上抛。"""

    ok: bool
    written: Tuple[MemoryEntry, ...] = ()
    skipped: int = 0
    superseded: int = 0
    dropped: int = 0
    via: str = ""
    error: str = ""
    candidates: int = 0


class MemoryExtractor:
    """把「对话轮次」变成「记忆条目」。

    ``model`` 是任意 ``ModelProvider``；抽取走 ``StructuredRunner``，所以模型不支持
    结构化输出时会自动降级到「提示词里说 schema + 本地校验」，而不是直接失败。
    """

    __slots__ = (
        "_buffer",
        "_buffer_tokens",
        "_clock",
        "_dropped",
        "_format",
        "_last_error",
        "_memory",
        "_merged",
        "_policy",
        "_runner",
        "_runs",
        "_superseded",
        "_system_prompt",
        "_task",
        "_written",
    )

    def __init__(
        self,
        memory: MemoryService,
        model: Any,
        *,
        policy: Optional[ExtractionPolicy] = None,
        format: Optional[ResponseFormat] = None,  # noqa: A002 - 与结构化模块同名更一致
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        schema: Optional[Mapping[str, Any]] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        if not isinstance(memory, MemoryService):
            raise TypeError("memory 必须是 MemoryService：抽取要能写进真正的记忆库")
        if not callable(getattr(model, "ainvoke", None)):
            raise TypeError("model 必须实现 ainvoke()（StructuredRunner 依赖它）")
        self._memory = memory
        self._policy = policy or ExtractionPolicy()
        self._format = format or ResponseFormat(
            kind=_requested_kind(model), schema=schema or DEFAULT_SCHEMA
        )
        self._runner = StructuredRunner(model, self._format)
        self._system_prompt = system_prompt
        self._clock = clock or time.time
        # 按 scope 累积：不同用户/会话的阈值各算各的，否则一个话痨用户会把别人的额度吃掉
        self._buffer: Dict[MemoryScope, List[str]] = {}
        self._buffer_tokens: Dict[MemoryScope, int] = {}
        self._task: Optional[asyncio.Task[Any]] = None
        self._runs = 0
        self._written = 0
        self._merged = 0
        self._superseded = 0
        self._dropped = 0
        self._last_error = ""

    # ------------------------------------------------------------------ 观测
    @property
    def policy(self) -> ExtractionPolicy:
        return self._policy

    @property
    def via(self) -> str:
        """实际用的结构化档位（``json_schema`` / ``json_object`` / ``none``）。"""
        return self._runner.via

    @property
    def last_error(self) -> str:
        return self._last_error

    def stats(self) -> Dict[str, Any]:
        """计数快照。``dropped`` 是最该被盯的数——它只会因为失败而增长。"""
        return {
            "runs": self._runs,
            "written": self._written,
            "merged": self._merged,
            "superseded": self._superseded,
            "dropped": self._dropped,
            "pending_turns": sum(len(items) for items in self._buffer.values()),
            "via": self._runner.via,
            "last_error": self._last_error,
        }

    # ------------------------------------------------------------------ 触发
    def observe(self, scope: MemoryScope, turn: str, *, tokens: Optional[int] = None) -> bool:
        """记录一轮对话。达到阈值就在**后台**抽一次；返回是否真的排上了。

        刻意是同步方法：调用方（对话主链路）只能"顺手喂一句"，不能 await 它。
        同一时刻只跑一个抽取任务——对话越快，排队越长是没意义的，直接合并。
        """
        if not turn or not turn.strip():
            return False
        if self._task is not None and not self._task.done():
            return False

        buffer = self._buffer.setdefault(scope, [])
        buffer.append(turn.strip())
        limit = self._policy.max_turns_per_flush
        if len(buffer) > limit:
            # 只保留最近的：更早的内容已被后面几轮覆盖或不再重要，且无限涨会吃内存
            del buffer[: len(buffer) - limit]
        self._buffer_tokens[scope] = self._buffer_tokens.get(scope, 0) + (
            rough_tokens(turn) if tokens is None else max(0, int(tokens))
        )

        policy = self._policy
        turns_ready = policy.every_turns > 0 and len(buffer) >= policy.every_turns
        tokens_ready = (
            policy.token_threshold > 0
            and self._buffer_tokens.get(scope, 0) >= policy.token_threshold
        )
        if not (turns_ready or tokens_ready):
            return False

        pending = tuple(buffer)
        buffer.clear()
        self._buffer_tokens[scope] = 0
        return self.schedule(scope, pending)

    def schedule(self, scope: MemoryScope, turns: Sequence[str]) -> bool:
        """把一次抽取丢进后台。已有任务在跑就返回 ``False``（不排队）。"""
        if self._task is not None and not self._task.done():
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 没有事件循环时静默丢弃比抛异常更糟：这里直接告诉调用方该怎么用
            raise RuntimeError(
                "schedule() 需要在事件循环里调用；同步上下文请 await flush()"
            ) from None
        self._task = loop.create_task(self.flush(scope, turns))
        self._task.add_done_callback(self._on_task_done)
        return True

    def _on_task_done(self, task: asyncio.Task[Any]) -> None:
        # flush() 自己吞掉业务异常；这里兜的是「连结果都拿不到」的极端情况
        # （比如 task 被取消）。不兜的话异常会挂成 "Task exception was never retrieved"。
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:  # pragma: no cover - flush 已兜底
            self._dropped += 1
            self._last_error = f"{type(exc).__name__}: {exc}"

    async def drain(self) -> None:
        """等当前后台任务结束（测试与优雅停机用）。"""
        if self._task is None:
            return
        try:
            await self._task
        except asyncio.CancelledError:  # pragma: no cover
            pass
        finally:
            self._task = None

    # ------------------------------------------------------------------ 抽取
    async def flush(
        self, scope: MemoryScope, turns: Sequence[str]
    ) -> ExtractResult:
        """立刻抽一次。**从不抛异常**——失败只体现在返回值的 ``ok``/``dropped`` 上。"""
        material = [item.strip() for item in turns if item and item.strip()]
        if not material:
            return ExtractResult(ok=True, candidates=0)

        self._runs += 1
        transcript = "\n".join(f"- {item}" for item in material)
        try:
            result = await self._runner.ainvoke(
                [Message.system(self._system_prompt), Message.user(transcript)]
            )
        except Exception as exc:  # noqa: BLE001 - 记忆失败绝不能拖垮对话
            self._dropped += 1
            self._last_error = f"{type(exc).__name__}: {exc}"
            return ExtractResult(ok=False, dropped=1, error=self._last_error)

        candidates = self._parse(result.value)
        if not candidates:
            return ExtractResult(ok=True, via=result.via, candidates=0)

        written: List[MemoryEntry] = []
        skipped = 0
        superseded = 0
        dropped = 0
        for candidate in candidates:
            try:
                entry, action = await self._apply(scope, candidate)
            except Exception as exc:  # noqa: BLE001 - 单条失败不影响其它条
                dropped += 1
                self._dropped += 1
                self._last_error = f"{type(exc).__name__}: {exc}"
                continue
            if entry is None:
                skipped += 1
            else:
                written.append(entry)
                if action == "superseded":
                    superseded += 1

        if written:
            self._written += len(written)
        if skipped:
            self._merged += skipped
        if superseded:
            self._superseded += superseded
        return ExtractResult(
            ok=True,
            written=tuple(written),
            skipped=skipped,
            superseded=superseded,
            dropped=dropped,
            via=result.via,
            candidates=len(candidates),
        )

    # ------------------------------------------------------------------ 合并
    async def _apply(
        self, scope: MemoryScope, candidate: Candidate
    ) -> Tuple[Optional[MemoryEntry], str]:
        """落一条候选。返回 ``(entry, action)``；``entry is None`` 表示"已经记过"。

        三种情况：

        - 没有旧值 → 新增（``action="written"``）
        - 有旧值且值相同 → 什么都不做（幂等，``action="unchanged"``）
        - 有旧值且值不同 → 覆盖并把旧值推进 ``meta["superseded"]``（``action="superseded"``）
        """
        kind = self._policy.kind
        key = (candidate.dedupe_key or f"{kind}:{candidate.key}").strip()
        existing = self._memory.get(scope, kind, key)

        if existing is None:
            entry = await self._memory.put(
                scope,
                kind,
                key,
                candidate.value,
                text=candidate.text or str(candidate.value),
                meta={"confidence": candidate.confidence, "source": "extractor"},
            )
            return entry, "written"

        if _same_value(existing.value, candidate.value):
            # 抬版本号会让乐观锁白失败一次，而内容其实没变
            return None, "unchanged"

        history = list(existing.meta.get("superseded", ()))
        history.append(
            {
                "value": _jsonable(existing.value),
                "text": existing.text,
                "version": existing.version,
                "at": _iso(self._clock()),
                # 旧值指向新版本号：链是「谁取代了谁」，不是单纯的时间序
                "superseded_by": existing.version + 1,
            }
        )
        if self._policy.max_history > 0:
            history = history[-self._policy.max_history :]
        else:
            history = []

        meta = {
            **existing.meta,
            "superseded": history,
            "confidence": candidate.confidence,
            "source": "extractor",
        }
        entry = await self._memory.put(
            scope,
            kind,
            key,
            candidate.value,
            text=candidate.text or str(candidate.value),
            meta=meta,
            expected_version=existing.version,
        )
        return entry, "superseded"

    # ------------------------------------------------------------------ 解析
    def _parse(self, value: Any) -> List[Candidate]:
        """把结构化结果翻译成候选。形状不对就整批丢弃（而不是猜）。"""
        if not isinstance(value, Mapping):
            self._dropped += 1
            self._last_error = f"抽取结果不是对象：{type(value).__name__}"
            return []
        facts = value.get("facts")
        if not isinstance(facts, list):
            self._dropped += 1
            self._last_error = "抽取结果缺少 facts 数组"
            return []

        candidates: List[Candidate] = []
        for item in facts:
            if not isinstance(item, Mapping):
                self._dropped += 1
                continue
            key = item.get("key")
            raw_value = item.get("value")
            if not isinstance(key, str) or not key.strip() or raw_value is None:
                self._dropped += 1
                continue
            confidence = _as_confidence(item.get("confidence"))
            if confidence < self._policy.min_confidence:
                continue
            text = item.get("text")
            dedupe = item.get("dedupe_key")
            try:
                candidates.append(
                    Candidate(
                        key=key,
                        value=raw_value,
                        text=text if isinstance(text, str) else "",
                        confidence=confidence,
                        dedupe_key=dedupe if isinstance(dedupe, str) else "",
                    )
                )
            except ValueError as exc:
                self._dropped += 1
                self._last_error = str(exc)
        return candidates


# ---------------------------------------------------------------------- 内部


def _requested_kind(model: Any) -> str:
    """我们要的格式（不是模型的能力）。

    两条区别很重要：

    - ``ResponseFormat.kind`` 是**请求**：声明 ``json_schema`` 就要求强约束，
      声明 ``json_object`` 就只要合法 JSON + 本地校验；
    - 模型**能不能**给，由 ``provider.capabilities.structured_output`` 决定，
      ``StructuredRunner.via`` 会按它降级到 ``json_object`` 或提示词兜底。

    所以这里绝不返回 ``none``：那会让 ``StructuredRunner`` 直接拒绝构造，而
    「模型不支持结构化」本该表现为 via 降级，不是构造期崩溃。
    """
    declared = getattr(getattr(model, "capabilities", None), "structured_output", None)
    return "json_schema" if declared == "json_schema" else STRUCTURED_JSON_OBJECT


def _same_value(left: Any, right: Any) -> bool:
    """值相等判定：先比类型再比值，避免 ``1 == True`` 这类跨类型"相等"。"""
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return float(left) == float(right)
    if isinstance(left, str) and isinstance(right, str):
        return left.strip() == right.strip()
    return _jsonable(left) == _jsonable(right)


def _jsonable(value: Any) -> Any:
    """把任意值收敛成可 JSON 序列化的形状（dict/list/str/num/bool/None）。

    旧值要进 ``meta`` 落库，``MemoryEntry`` 会做一次 json.dumps 校验；不归一化的话
    一个自定义对象就能让整条记忆写不进去。
    """
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    return str(value)


def _as_confidence(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 1.0
    return min(1.0, max(0.0, float(value)))


def _iso(now: float) -> str:
    return datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
