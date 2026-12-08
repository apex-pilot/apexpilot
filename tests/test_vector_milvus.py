"""MilvusVectorStore：真实集成测试（用 milvus-lite 嵌入式实例）。

为什么不用 mock：Milvus 的返回结构在 ``query`` 和 ``search`` 之间不一致
（前者扁平、后者嵌套在 ``entity`` 里），mock 写出来的一定是我以为的形状，
测不出这个差异。真实实例能暴露它——本文件的第一条 bug 就是这么抓到的。

没有 milvus-lite 时整文件跳过，不阻塞 CI。
"""

from __future__ import annotations

import pytest

from apexpilot.adapters.vector import MemoryVectorStore, MilvusVectorStore
from apexpilot.adapters.vector.milvus import _ids_filter, _to_milvus_filter
from apexpilot.kernel.vector import (
    DimensionMismatchError,
    VectorError,
    VectorHit,
    VectorRecord,
    VectorStore,
)

pytest.importorskip("pymilvus", reason="需要 pymilvus extras")
pytest.importorskip("milvus_lite", reason="需要 milvus-lite 做嵌入式实例")


def _records() -> list[VectorRecord]:
    return [
        VectorRecord(id="a", vector=(1.0, 0.0, 0.0), meta={"doc_id": "d1"}),
        VectorRecord(id="b", vector=(0.0, 1.0, 0.0), meta={"doc_id": "d2"}),
        VectorRecord(id="c", vector=(0.7, 0.7, 0.0), meta={"doc_id": "d1"}),
    ]


@pytest.fixture
def store(tmp_path):
    return MilvusVectorStore(uri=str(tmp_path / "milvus.db"), collection="t", dim=3)


class TestProtocol:
    def test_is_vector_store(self, store):
        assert isinstance(store, VectorStore)

    def test_collection_created(self, store):
        assert store.count() == 0


class TestBasicOps:
    def test_upsert_and_count(self, store):
        assert store.upsert(_records()) == 3
        assert store.count() == 3

    def test_upsert_overwrites(self, store):
        store.upsert([VectorRecord(id="a", vector=(1.0, 0.0, 0.0))])
        store.upsert([VectorRecord(id="a", vector=(0.0, 1.0, 0.0))])
        assert store.count() == 1
        assert store.get("a").vector == pytest.approx((0.0, 1.0, 0.0))

    def test_upsert_empty(self, store):
        assert store.upsert([]) == 0

    def test_get_roundtrip(self, store):
        store.upsert([VectorRecord(id="a", vector=(1.0, 2.0, 3.0), meta={"doc_id": "x"})])
        record = store.get("a")
        assert record.id == "a"
        assert record.vector == pytest.approx((1.0, 2.0, 3.0))
        assert record.meta == {"doc_id": "x"}

    def test_get_missing(self, store):
        assert store.get("nope") is None

    def test_get_many(self, store):
        store.upsert(_records())
        assert {r.id for r in store.get_many(["a", "c"])} == {"a", "c"}

    def test_delete_real_count(self, store):
        store.upsert(_records())
        assert store.delete(["a", "not-exist"]) == 1
        assert store.count() == 2

    def test_clear(self, store):
        store.upsert(_records())
        store.clear()
        assert store.count() == 0
        # 重建后还能继续写
        store.upsert([VectorRecord(id="z", vector=(1.0, 0.0, 0.0))])
        assert store.count() == 1


class TestSearch:
    def test_orders_by_similarity(self, store):
        store.upsert(_records())
        hits = store.search((1.0, 0.0, 0.0), top_k=3)

        assert [hit.id for hit in hits] == ["a", "c", "b"]
        assert hits[0].score == pytest.approx(1.0, abs=1e-5)
        assert hits[-1].score == pytest.approx(0.0, abs=1e-5)

    def test_same_ranking_as_memory_store(self, store):
        """核心断言：三种实现（memory / chroma / milvus）必须给同一排序。"""
        memory = MemoryVectorStore(dim=3)
        memory.upsert(_records())
        store.upsert(_records())

        query = (0.8, 0.4, 0.1)
        milvus_hits = store.search(query, top_k=3)
        memory_hits = memory.search(query, top_k=3)

        assert [h.id for h in milvus_hits] == [h.id for h in memory_hits]
        assert [h.score for h in milvus_hits] == pytest.approx(
            [h.score for h in memory_hits], abs=1e-5
        )

    def test_meta_is_not_nested_entity(self, store):
        """search 的 dynamic field 藏在 entity 里，必须摊平——不能把整行当 meta。"""
        store.upsert(_records())
        hits = store.search((1.0, 0.0, 0.0), top_k=1)

        assert hits[0].meta == {"doc_id": "d1"}
        assert "entity" not in hits[0].meta

    def test_where_filter(self, store):
        store.upsert(_records())
        hits = store.search((1.0, 0.0, 0.0), top_k=3, where={"doc_id": "d1"})
        assert {hit.id for hit in hits} == {"a", "c"}

    def test_where_numeric(self, store):
        store.upsert(
            [VectorRecord(id="a", vector=(1.0, 0.0, 0.0), meta={"page": 3})]
        )
        hits = store.search((1.0, 0.0, 0.0), top_k=1, where={"page": 3})
        assert len(hits) == 1

    def test_top_k_truncates(self, store):
        store.upsert(_records())
        assert len(store.search((1.0, 0.0, 0.0), top_k=2)) == 2

    def test_invalid_top_k(self, store):
        with pytest.raises(ValueError, match="top_k 必须为正数"):
            store.search((1.0, 0.0, 0.0), top_k=0)

    def test_returns_hits(self, store):
        store.upsert(_records())
        hits = store.search((1.0, 0.0, 0.0), top_k=1)
        assert isinstance(hits, tuple)
        assert isinstance(hits[0], VectorHit)


class TestDimGuard:
    def test_upsert_wrong_dim(self, store):
        with pytest.raises(DimensionMismatchError):
            store.upsert([VectorRecord(id="x", vector=(1.0, 0.0))])

    def test_search_wrong_dim(self, store):
        with pytest.raises(DimensionMismatchError):
            store.search((1.0, 0.0), top_k=1)

    def test_reopen_with_other_dim_raises(self, tmp_path):
        path = str(tmp_path / "dim.db")
        MilvusVectorStore(uri=path, collection="t", dim=3)
        with pytest.raises(DimensionMismatchError):
            MilvusVectorStore(uri=path, collection="t", dim=8)


class TestMetaDegradation:
    def test_complex_meta_serialized(self, store):
        store.upsert(
            [
                VectorRecord(
                    id="a",
                    vector=(1.0, 0.0, 0.0),
                    meta={"tags": ["x", "y"], "skip": None, "n": 5},
                )
            ]
        )
        meta = store.get("a").meta
        assert "skip" not in meta
        assert meta["n"] == 5
        assert "'x'" in meta["tags"] or '"x"' in meta["tags"]


class TestValidation:
    def test_invalid_dim(self):
        with pytest.raises(ValueError, match="dim 必须为正数"):
            MilvusVectorStore(dim=0)

    def test_empty_collection(self):
        with pytest.raises(ValueError, match="collection 不能为空"):
            MilvusVectorStore(collection="  ", dim=3)

    def test_id_too_long(self, store):
        with pytest.raises(VectorError, match="超过 Milvus 主键上限"):
            store.upsert([VectorRecord(id="x" * 600, vector=(1.0, 0.0, 0.0))])


class TestFilterBuilders:
    """表达式拼接是纯函数，单独测更直接。"""

    def test_ids_filter(self):
        assert _ids_filter(["a", "b"]) == 'id in ["a", "b"]'

    def test_ids_filter_escapes_quotes(self):
        assert _ids_filter(['a"b']) == 'id in ["a\\"b"]'

    def test_where_string(self):
        assert _to_milvus_filter({"doc_id": "d1"}) == 'doc_id == "d1"'

    def test_where_multi_is_and(self):
        assert _to_milvus_filter({"a": "x", "b": 1}) == 'a == "x" and b == 1'

    def test_where_bool(self):
        assert _to_milvus_filter({"ok": True}) == "ok == true"

    def test_where_rejects_complex_type(self):
        with pytest.raises(VectorError, match="只支持 str/int/float/bool"):
            _to_milvus_filter({"tags": ["x"]})
