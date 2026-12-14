"""重排策略：四套实现，可选。

向量检索负责「从全库里捞出可能相关的 N 条」，重排负责「把这 N 条排对」。两者是
不同的活：粗召回要宽，重排要准。

四套实现各有代价，没有免费的：

- :class:`KeywordReranker`（默认）——只用标准库、微秒级，靠字面重叠补向量的盲区；
- :class:`NoReranker`——不排，直接截断。确定、可预测，适合「向量已经很准」的场景；
- :class:`LLMReranker`——用模型打分，效果好但每次检索多一次模型调用；
- :class:`HttpReranker`——调专用的交叉编码器服务（Cohere / BGE / SiliconFlow 形状），
  比 LLM 打分更准也更便宜，是检索链路的常规配置。
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import urllib.error
import urllib.request
from dataclasses import replace
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Mapping,
    Protocol,
    Sequence,
    Tuple,
    runtime_checkable,
)

from ...agentkit.message import Message

if TYPE_CHECKING:  # 仅为类型检查：运行时不需要 import 模型层
    from ...agentkit.model import ModelProvider

from .models import SearchHit

__all__ = (
    "HttpReranker",
    "KeywordReranker",
    "LLMReranker",
    "NoReranker",
    "Reranker",
    "default_reranker",
    "reranker_by_name",
)

_WORD = re.compile(r"[a-z0-9_]{2,}")
_SPACE = re.compile(r"\s+")
_JSON_ARRAY = re.compile(r"\[.*\]", re.S)


@runtime_checkable
class Reranker(Protocol):
    """对候选结果重新排序。

    **统一 async**：三套实现里只有 LLM 需要 await。但让签名一致比让调用方按类型
    分别处理要好——`async def` 里直接 return 的代价是零。
    """

    async def arerank(
        self, query: str, hits: Sequence[SearchHit], *, top_k: int
    ) -> Tuple[SearchHit, ...]: ...


class NoReranker:
    """不重排，直接截断。"""

    async def arerank(
        self, query: str, hits: Sequence[SearchHit], *, top_k: int
    ) -> Tuple[SearchHit, ...]:
        _ = query
        return tuple(hits[:top_k])


def _terms(text: str) -> frozenset[str]:
    """取词项：英文/数字按词，中文按字符二元组。

    不引入分词库。中文没有词边界，二元组是只用标准库时最实用的近似——`"模型网关"`
    → `{模型, 型网, 网关}`，足够判断「这段话里有没有出现过这串字」。
    """
    lowered = text.lower()
    words = set(_WORD.findall(lowered))
    compact = _SPACE.sub("", lowered)
    bigrams = {compact[index : index + 2] for index in range(len(compact) - 1)}
    return frozenset(words | bigrams)


class KeywordReranker:
    """字面重叠 + 向量分加权融合。

    它补的是向量的盲区：向量把 ``GPT-4`` 和 ``GPT-4o`` 放得很近（同一类东西），
    但用户问 ``GPT-4o`` 时想看的只有后者。字面匹配能区分这种差别，而这类「型号 /
    专有名词」查询在工程文档里占相当比例。

    反向的盲区它也救不了：用户问「大模型」而文档写「LLM」，字面完全不重叠，
    那要靠向量（或真正的语义重排）。
    """

    def __init__(self, *, vector_weight: float = 0.6, keyword_weight: float = 0.4) -> None:
        if vector_weight < 0 or keyword_weight < 0:
            raise ValueError("权重不能为负")
        if vector_weight + keyword_weight <= 0:
            raise ValueError("两个权重不能同时为 0")
        total = vector_weight + keyword_weight
        self._vector_weight = vector_weight / total
        self._keyword_weight = keyword_weight / total

    async def arerank(
        self, query: str, hits: Sequence[SearchHit], *, top_k: int
    ) -> Tuple[SearchHit, ...]:
        if not hits:
            return ()
        query_terms = _terms(query)
        scored: list[SearchHit] = []
        for hit in hits:
            overlap = 0.0
            if query_terms:
                doc_terms = _terms(hit.chunk.text)
                overlap = len(query_terms & doc_terms) / len(query_terms)
            vector_score = hit.vector_score if hit.vector_score is not None else 0.0
            final = self._vector_weight * vector_score + self._keyword_weight * overlap
            scored.append(replace(hit, score=final, rerank_score=overlap))
        # 同分按 chunk_id 升序：结果必须确定，否则同样查询两次可能不同
        scored.sort(key=lambda item: (-item.score, item.chunk.chunk_id))
        return tuple(scored[:top_k])


def _sigmoid(value: float) -> float:
    """把任意实数压到 (0, 1)。

    很多 rerank 服务返回未归一化的 logit（如 ``-3.2``），跨查询不可比，也不能
    直接和向量分混算。溢出时按符号取边界值，不抛异常。
    """
    try:
        return 1.0 / (1.0 + math.exp(-value))
    except OverflowError:
        return 0.0 if value < 0 else 1.0


def _urllib_transport(
    url: str, headers: Mapping[str, str], body: bytes, timeout: float
) -> Mapping[str, Any]:
    """默认发送函数：只用标准库 urllib。"""
    request = urllib.request.Request(
        url, data=body, headers=dict(headers), method="POST"
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class HttpReranker:
    """调专用 rerank 服务重新排序（Cohere / BGE / SiliconFlow 兼容形状）。

    请求：``POST {base_url}``，body ``{"model", "query", "documents": [...]}``
    响应：``{"results": [{"index": 0, "relevance_score": 0.93}, ...]}``

    **为什么不复用 :class:`LLMReranker`**：专用 reranker 是交叉编码器，对
    ``(query, doc)`` 成对打分，比让 LLM 读一遍更准、更便宜、也更稳定。这是检索
    链路的常规配置，不该让每个宿主自己写一遍 HTTP。

    **失败保留原序**：重排是增强，服务挂了不该让检索不可用，更不该把分数覆盖成
    0——那会把原本正确的顺序打乱。出错时原样返回前 ``top_k`` 条。

    :param base_url: 重排接口地址（**完整 URL**，不是前缀）
    :param model: 模型名。多数网关要求带上，但不一定校验
    :param api_key: 密钥；空串时不发 Authorization 头
    :param normalize: 对分数做 sigmoid。未经归一化的 logit 跨查询不可比；
        归一化后落在 (0, 1)，便于与向量分混合排序
    :param timeout: 单次请求超时（秒）
    :param transport: 可注入的发送函数，签名
        ``(url, headers, body, timeout) -> dict``。默认用 urllib；
        测试与自建连接池都从这里接
    """

    __slots__ = ("_url", "_model", "_api_key", "_normalize", "_timeout", "_transport")

    def __init__(
        self,
        *,
        base_url: str,
        model: str = "",
        api_key: str = "",
        normalize: bool = True,
        timeout: float = 30.0,
        transport: (
            Callable[[str, Mapping[str, str], bytes, float], Mapping[str, Any]] | None
        ) = None,
    ) -> None:
        if not base_url or not base_url.strip():
            raise ValueError("HttpReranker 需要 base_url（完整接口地址）")
        if timeout <= 0:
            raise ValueError(f"timeout 必须为正数，当前 {timeout!r}")
        self._url = base_url.strip()
        self._model = model.strip()
        self._api_key = api_key
        self._normalize = normalize
        self._timeout = timeout
        self._transport = transport or _urllib_transport

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    @staticmethod
    def _scores(payload: Mapping[str, Any], count: int) -> list[float] | None:
        """按 ``index`` 把分数填回原顺序。格式不对返回 ``None``（调用方保留原序）。"""
        results = payload.get("results")
        if not isinstance(results, list) or not results:
            return None
        scores = [0.0] * count
        for item in results:
            if not isinstance(item, Mapping):
                continue
            try:
                index = int(item.get("index", -1))
            except (TypeError, ValueError):
                continue
            if not 0 <= index < count:
                continue
            try:
                scores[index] = float(item.get("relevance_score", 0.0))
            except (TypeError, ValueError):
                scores[index] = 0.0
        return scores

    async def arerank(
        self, query: str, hits: Sequence[SearchHit], *, top_k: int
    ) -> Tuple[SearchHit, ...]:
        if not hits or top_k <= 0:
            return ()
        text = (query or "").strip()
        if not text:
            return tuple(hits[:top_k])

        body: dict[str, Any] = {
            "query": text,
            "documents": [hit.chunk.text for hit in hits],
        }
        if self._model:
            body["model"] = self._model
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")

        try:
            payload = await asyncio.to_thread(
                self._transport, self._url, self._headers(), raw, self._timeout
            )
            scores = self._scores(payload, len(hits))
        except Exception:  # noqa: BLE001 - 服务不可用不该拖垮检索
            return tuple(hits[:top_k])

        if scores is None:
            return tuple(hits[:top_k])
        if self._normalize:
            scores = [_sigmoid(value) for value in scores]

        ranked = sorted(
            zip(hits, scores), key=lambda pair: (-pair[1], pair[0].chunk.chunk_id)
        )
        return tuple(
            replace(hit, score=score, rerank_score=score)
            for hit, score in ranked[:top_k]
        )


class LLMReranker:
    """让模型给每个候选打相关性分（0-10），再按分排序。

    接受 ``ModelProvider`` 而不是 ``ModelGateway``：网关的路由与配额语义属于调用方，
    重排不该在背后偷偷消耗配额。谁装配、用哪个模型、算谁的额度，由调用方决定。

    模型输出解析失败时**不抛错、也不虚构分数**：解析到几条用几条，没解析到的保持
    原向量分。理由是「重排失败」不该让整次检索失败——但调用方能从
    ``rerank_score is None`` 看出这一条没被真正重排过。
    """

    def __init__(self, provider: "ModelProvider", *, snippet_chars: int = 500) -> None:
        if provider is None or not callable(getattr(provider, "ainvoke", None)):
            raise TypeError("LLMReranker 需要一个实现 ainvoke() 的 ModelProvider")
        if snippet_chars < 1:
            raise ValueError(f"snippet_chars 必须为正数，当前为 {snippet_chars}")
        self._provider = provider
        self._snippet_chars = snippet_chars

    async def arerank(
        self, query: str, hits: Sequence[SearchHit], *, top_k: int
    ) -> Tuple[SearchHit, ...]:
        if not hits:
            return ()
        response = await self._provider.ainvoke([Message.user(self._prompt(query, hits))])
        raw = response.message.text or ""
        scores = _parse_scores(raw, len(hits))
        if not scores:
            # 一条都没解析出来：保持原顺序原分，不假装重排过
            return tuple(hits[:top_k])

        ranked: list[SearchHit] = []
        for index, hit in enumerate(hits):
            value = scores.get(index)
            if value is None:
                ranked.append(hit)
                continue
            normalized = max(0.0, min(1.0, value / 10.0))
            ranked.append(replace(hit, score=normalized, rerank_score=normalized))
        ranked.sort(key=lambda item: (-item.score, item.chunk.chunk_id))
        return tuple(ranked[:top_k])

    def _prompt(self, query: str, hits: Sequence[SearchHit]) -> str:
        lines = [
            "你是一个检索结果排序器。判断每个候选片段与查询的相关程度。",
            "打分 0-10：0 表示完全无关，10 表示完整回答了查询。",
            '只输出一个 JSON 数组，形如 [{"id": 1, "score": 8}]，不要任何其他文字。',
            "",
            f"查询：{query}",
            "",
            "候选：",
        ]
        for index, hit in enumerate(hits, start=1):
            snippet = hit.chunk.text[: self._snippet_chars].replace("\n", " ")
            lines.append(f"[{index}] {snippet}")
        return "\n".join(lines)


def _parse_scores(text: str, count: int) -> dict[int, float]:
    """从模型输出里抠出 ``{下标: 分数}``，越界与非法项丢弃。"""
    match = _JSON_ARRAY.search(text)
    if not match:
        return {}
    try:
        payload = json.loads(match.group(0))
    except (ValueError, TypeError):
        return {}
    if not isinstance(payload, list):
        return {}
    scores: dict[int, float] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        try:
            index = int(item["id"]) - 1
            value = float(item["score"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= index < count:
            scores[index] = value
    return scores


def default_reranker() -> Reranker:
    return KeywordReranker()


def reranker_by_name(name: str, *, provider: "ModelProvider | None" = None) -> Reranker:
    """按名字取策略，供配置与试验台面板使用。"""
    if name == "keyword":
        return KeywordReranker()
    if name == "none":
        return NoReranker()
    if name == "llm":
        if provider is None:
            raise ValueError("llm 重排需要一个 ModelProvider；请显式传入")
        return LLMReranker(provider)
    if name == "http":
        # 不是遗漏：http 重排必须知道服务地址，光靠一个名字构造不出来
        raise ValueError(
            "http 重排需要服务地址，请显式构造 "
            "HttpReranker(base_url=..., model=..., api_key=...)"
        )
    raise ValueError(f"未知重排策略 {name!r}；可选：keyword, none, llm, http")
