"""HttpReranker：专用 rerank 服务适配。

重点守卫四件事：

1. **按服务返回的分数重排**，并且 `score` / `rerank_score` 都写上；
2. **服务挂了要保留原序**——重排是增强，不该让检索整体不可用，
   更不能把分数覆盖成 0 把原本正确的顺序打乱；
3. **响应格式不对也要保留原序**，不能静默把所有分数当 0；
4. **请求体形状对**（`query` / `documents` / `model`），否则服务端会报 400
   而错误信息往往看不出是哪个字段。
"""

from __future__ import annotations

import json

import pytest

from apexpilot.modules.knowledge import Chunk, SearchHit
from apexpilot.modules.knowledge.rerank import HttpReranker


def _hit(index: int, text: str, score: float = 0.5) -> SearchHit:
    return SearchHit(
        chunk=Chunk.build(doc_id="d1", index=index, text=text),
        score=score,
        vector_score=score,
    )


def _transport(scores, captured: dict | None = None):
    """假服务：按 index 返回给定分数。"""

    def fn(url, headers, body, timeout):
        if captured is not None:
            captured["url"] = url
            captured["headers"] = dict(headers)
            captured["payload"] = json.loads(body)
            captured["timeout"] = timeout
        return {
            "results": [
                {"index": i, "relevance_score": s} for i, s in enumerate(scores)
            ]
        }

    return fn


# ------------------------------------------------------------- 正常路径


async def test_reorders_by_service_scores() -> None:
    """服务把第 3 条打最高分，它就该排第一。"""
    hits = [_hit(0, "alpha"), _hit(1, "beta"), _hit(2, "gamma")]
    # normalize=False 好断言：分数原样透传
    reranker = HttpReranker(
        base_url="http://svc/rerank", normalize=False, transport=_transport([0.1, 0.2, 0.9])
    )

    out = await reranker.arerank("q", hits, top_k=3)

    assert [h.chunk.index for h in out] == [2, 1, 0]
    assert out[0].score == 0.9
    assert out[0].rerank_score == 0.9
    # 向量分保留原值，便于诊断「是被重排压下去的还是召回就没找到」
    assert out[0].vector_score == 0.5


async def test_top_k_truncates() -> None:
    hits = [_hit(i, f"t{i}") for i in range(5)]
    reranker = HttpReranker(
        base_url="http://svc/rerank", transport=_transport([0.5] * 5)
    )

    out = await reranker.arerank("q", hits, top_k=2)

    assert len(out) == 2


async def test_request_body_shape() -> None:
    """请求体必须带 query 与 documents，model 非空时才带。"""
    captured: dict = {}
    hits = [_hit(0, "第一段"), _hit(1, "第二段")]
    reranker = HttpReranker(
        base_url="http://svc/rerank",
        model="bge-reranker-v2-m3",
        api_key="sk-test",
        transport=_transport([0.5, 0.5], captured),
    )

    await reranker.arerank("查询词", hits, top_k=2)

    assert captured["url"] == "http://svc/rerank"
    assert captured["payload"]["query"] == "查询词"
    assert captured["payload"]["documents"] == ["第一段", "第二段"]
    assert captured["payload"]["model"] == "bge-reranker-v2-m3"
    assert captured["headers"]["Authorization"] == "Bearer sk-test"


async def test_model_omitted_when_empty() -> None:
    captured: dict = {}
    reranker = HttpReranker(
        base_url="http://svc/rerank", transport=_transport([0.5], captured)
    )

    await reranker.arerank("q", [_hit(0, "x")], top_k=1)

    assert "model" not in captured["payload"]


async def test_no_auth_header_when_key_empty() -> None:
    captured: dict = {}
    reranker = HttpReranker(
        base_url="http://svc/rerank", transport=_transport([0.5], captured)
    )

    await reranker.arerank("q", [_hit(0, "x")], top_k=1)

    assert "Authorization" not in captured["headers"]


# ------------------------------------------------------------- 归一化


async def test_normalize_applies_sigmoid() -> None:
    """未归一化的 logit 要压到 (0,1)，否则和向量分混算时量纲不一致。"""
    hits = [_hit(0, "a"), _hit(1, "b")]
    reranker = HttpReranker(
        base_url="http://svc/rerank", normalize=True, transport=_transport([0.0, 100.0])
    )

    out = await reranker.arerank("q", hits, top_k=2)

    assert out[0].score == pytest.approx(1.0, abs=1e-6)  # sigmoid(100) ≈ 1
    assert out[1].score == pytest.approx(0.5)  # sigmoid(0) = 0.5


# ------------------------------------------------------------- 失败保留原序


async def test_service_failure_keeps_original_order() -> None:
    """服务不可用：原样返回，不能把分数覆盖成 0。"""

    def boom(url, headers, body, timeout):
        raise ConnectionError("service down")

    hits = [_hit(0, "a", score=0.9), _hit(1, "b", score=0.8)]
    reranker = HttpReranker(base_url="http://svc/rerank", transport=boom)

    out = await reranker.arerank("q", hits, top_k=2)

    assert [h.chunk.index for h in out] == [0, 1]
    assert out[0].score == 0.9  # 原始分保住


async def test_malformed_response_keeps_original_order() -> None:
    """响应里没有 results：同样保留原序，而不是全给 0 分。"""

    def bad(url, headers, body, timeout):
        return {"unexpected": "shape"}

    hits = [_hit(0, "a", score=0.9), _hit(1, "b", score=0.1)]
    reranker = HttpReranker(base_url="http://svc/rerank", transport=bad)

    out = await reranker.arerank("q", hits, top_k=2)

    assert [h.chunk.index for h in out] == [0, 1]
    assert out[0].score == 0.9


async def test_out_of_range_index_ignored() -> None:
    """服务返回越界 index：忽略那一条，不能让程序崩。"""

    def weird(url, headers, body, timeout):
        return {
            "results": [
                {"index": 99, "relevance_score": 9.9},
                {"index": 0, "relevance_score": 0.5},
            ]
        }

    hits = [_hit(0, "a")]
    reranker = HttpReranker(
        base_url="http://svc/rerank", normalize=False, transport=weird
    )

    out = await reranker.arerank("q", hits, top_k=1)

    assert out[0].chunk.index == 0
    assert out[0].score == 0.5


# ------------------------------------------------------------- 边界与参数


async def test_empty_inputs() -> None:
    reranker = HttpReranker(base_url="http://svc/rerank", transport=_transport([]))
    assert await reranker.arerank("q", [], top_k=3) == ()
    # top_k <= 0 直接返回空
    assert await reranker.arerank("q", [_hit(0, "a")], top_k=0) == ()


async def test_blank_query_returns_unranked() -> None:
    """空查询：没有可打分的对象，原样返回。"""
    hits = [_hit(0, "a"), _hit(1, "b")]
    reranker = HttpReranker(base_url="http://svc/rerank", transport=_transport([9.0, 0.0]))

    out = await reranker.arerank("   ", hits, top_k=2)

    assert [h.chunk.index for h in out] == [0, 1]


def test_rejects_bad_params() -> None:
    with pytest.raises(ValueError, match="base_url"):
        HttpReranker(base_url="")
    with pytest.raises(ValueError, match="timeout"):
        HttpReranker(base_url="http://x", timeout=0)
