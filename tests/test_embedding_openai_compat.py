"""OpenAI 兼容嵌入：协议完整性、批量分片、错误处理、语义标注。

重点守卫三件事（对应 ``EmbeddingProvider`` 协议的三条硬约束）：

1. ``aembed`` 返回条数与入参**严格一致**——少一条就会让「第 i 个 chunk 配第 i 个
   向量」失效，错位在检索时表现为「搜到了别的段落」，极难查；
2. 维度与 ``dim`` 一致；
3. 失败必须抛 ``EmbeddingError``（带可读原因），不能返回半截或补零。
"""

from __future__ import annotations

import json
import urllib.error

import pytest

from apexpilot.adapters.embedding import HashingEmbedding, OpenAICompatEmbedding
from apexpilot.kernel.embedding import EmbeddingError


def _fake_transport(vector_dim: int = 4, *, reorder: bool = False):
    """返回固定向量的假 transport，记录每次请求以便断言分片。"""
    calls: list[dict] = []

    def transport(url, headers, body, timeout):
        payload = json.loads(body)
        calls.append({"url": url, "headers": headers, "payload": payload, "timeout": timeout})
        items = [
            {"index": i, "embedding": [float(i + 1)] * vector_dim}
            for i in range(len(payload["input"]))
        ]
        if reorder:
            items.reverse()
        return {"data": items}

    transport.calls = calls  # type: ignore[attr-defined]
    return transport


def _make(transport, **kwargs) -> OpenAICompatEmbedding:
    return OpenAICompatEmbedding(api_key="k", dim=4, transport=transport, **kwargs)


# --------------------------------------------------------------- 构造校验


def test_requires_api_key() -> None:
    with pytest.raises(EmbeddingError, match="api_key"):
        OpenAICompatEmbedding(api_key="")


def test_requires_known_dim_for_unknown_model() -> None:
    with pytest.raises(EmbeddingError, match="未知模型"):
        OpenAICompatEmbedding(api_key="k", model="mystery-model")


def test_known_model_dim_is_inferred() -> None:
    emb = OpenAICompatEmbedding(api_key="k", model="text-embedding-3-small")
    assert emb.dim == 1536
    emb2 = OpenAICompatEmbedding(api_key="k", model="text-embedding-3-large")
    assert emb2.dim == 3072


def test_model_name_with_tag_resolves_dim() -> None:
    """ollama 拉下来的模型名带 ``:latest``，不该因此要求显式传 dim。

    这是实际踩到的：宿主库里配的 ``bge-m3:latest``，维度表里是 ``bge-m3``，
    精确匹配失败会抛「未知模型」——但调用方并不知道 SDK 有这么一张维度表，
    更不知道问题出在一个 tag 后缀上。
    """
    emb = OpenAICompatEmbedding(api_key="k", model="bge-m3:latest")
    assert emb.dim == 1024
    # model_id 必须保留**原始**名字（带 tag）：排查「换了模型没重入库」时，
    # 去掉 tag 反而丢掉了区分度
    assert "bge-m3:latest" in emb.model_id


def test_tag_stripping_does_not_mask_real_unknown_model() -> None:
    """去 tag 只对已知模型生效，不能把真正的未知模型蒙混过关。"""
    with pytest.raises(EmbeddingError, match="未知模型"):
        OpenAICompatEmbedding(api_key="k", model="mystery-model:v2")


def test_explicit_dim_wins_over_table() -> None:
    """显式 dim 优先级最高——换维度是要换模型的人才会做的事，得允许。"""
    emb = OpenAICompatEmbedding(api_key="k", model="bge-m3:latest", dim=768)
    assert emb.dim == 768


def test_rejects_bad_params() -> None:
    with pytest.raises(EmbeddingError):
        OpenAICompatEmbedding(api_key="k", dim=0)
    with pytest.raises(EmbeddingError):
        OpenAICompatEmbedding(api_key="k", dim=4, batch_size=0)


# --------------------------------------------------------------- 正常路径


async def test_embeds_and_returns_matching_count() -> None:
    transport = _fake_transport()
    emb = _make(transport)
    out = await emb.aembed(["a", "b", "c"])
    assert len(out) == 3
    assert all(len(vec) == 4 for vec in out)
    assert transport.calls[0]["url"].endswith("/embeddings")
    assert transport.calls[0]["headers"]["Authorization"] == "Bearer k"


async def test_empty_input_returns_empty() -> None:
    emb = _make(_fake_transport())
    assert await emb.aembed([]) == ()


async def test_batches_by_batch_size() -> None:
    transport = _fake_transport()
    emb = _make(transport, batch_size=2)
    out = await emb.aembed(["a", "b", "c", "d", "e"])
    assert len(out) == 5
    # 5 条 / 每批 2 条 → 3 次请求
    assert len(transport.calls) == 3
    assert [len(c["payload"]["input"]) for c in transport.calls] == [2, 2, 1]


async def test_out_of_order_response_is_reordered_by_index() -> None:
    transport = _fake_transport(reorder=True)
    emb = _make(transport)
    out = await emb.aembed(["x", "y", "z"])
    # 假 transport 里第 i 条的向量是 [i+1]*dim，乱序返回后仍应按 index 归位
    assert out[0][0] == 1.0
    assert out[1][0] == 2.0
    assert out[2][0] == 3.0


async def test_non_string_input_rejected() -> None:
    emb = _make(_fake_transport())
    with pytest.raises(EmbeddingError, match="不是字符串"):
        await emb.aembed(["ok", 123])  # type: ignore[list-item]


# --------------------------------------------------------------- 失败路径


async def test_missing_data_field_raises() -> None:
    def bad(url, headers, body, timeout):
        return {"oops": True}

    with pytest.raises(EmbeddingError, match="data"):
        await _make(bad).aembed(["a"])


async def test_dimension_mismatch_raises() -> None:
    def wrong_dim(url, headers, body, timeout):
        return {"data": [{"index": 0, "embedding": [1.0, 2.0]}]}  # 只有 2 维

    with pytest.raises(EmbeddingError, match="维度不符"):
        await _make(wrong_dim).aembed(["a"])


async def test_count_mismatch_raises() -> None:
    """响应少一条必须报错——补零或静默截断都会让向量与 chunk 错位。"""

    def short(url, headers, body, timeout):
        return {"data": [{"index": 0, "embedding": [1.0, 0, 0, 0]}]}

    with pytest.raises(EmbeddingError, match="条数不符"):
        await _make(short).aembed(["a", "b"])


async def test_missing_embedding_field_raises() -> None:
    def bad(url, headers, body, timeout):
        return {"data": [{"index": 0}]}

    with pytest.raises(EmbeddingError, match="缺少 embedding"):
        await _make(bad).aembed(["a"])


def test_urllib_transport_maps_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from apexpilot.adapters.embedding import openai_compat

    def boom(*args, **kwargs):
        raise urllib.error.HTTPError(
            url="http://x", code=401, msg="unauthorized", hdrs=None, fp=None
        )

    monkeypatch.setattr(openai_compat.urllib.request, "urlopen", boom)
    with pytest.raises(EmbeddingError, match="HTTP 401"):
        openai_compat._urllib_transport("http://x", {}, b"{}", 1.0)


def test_urllib_transport_maps_connection_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from apexpilot.adapters.embedding import openai_compat

    def boom(*args, **kwargs):
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(openai_compat.urllib.request, "urlopen", boom)
    with pytest.raises(EmbeddingError, match="不可达"):
        openai_compat._urllib_transport("http://x", {}, b"{}", 1.0)


# --------------------------------------------------------------- 语义标注


def test_semantic_flags_are_honest() -> None:
    """这是 §5-2 的门禁：使用者必须能从 API 上判断「检索是不是语义的」。"""
    assert HashingEmbedding().is_semantic is False
    assert OpenAICompatEmbedding(api_key="k", dim=4).is_semantic is True


def test_model_id_distinguishes_gateways() -> None:
    a = OpenAICompatEmbedding(api_key="k", dim=4, base_url="https://api.openai.com/v1")
    b = OpenAICompatEmbedding(api_key="k", dim=4, base_url="https://gw.internal/v1")
    assert a.model_id != b.model_id
    assert "openai.com" in a.model_id and "gw.internal" in b.model_id
