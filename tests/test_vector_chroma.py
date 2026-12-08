"""ChromaVectorStore：持久化向量库实现。

重点验两件事：

1. **口径与 MemoryVectorStore 一致**——同样的数据、同样的查询，排序必须相同。
   否则「本地开发用内存、线上用 Chroma」会得到不同结果，且很难查。
2. **持久化真的生效**——换个实例重开同一目录，数据还在。
"""

from __future__ import annotations

import pytest

from apexpilot.adapters.vector import ChromaVectorStore, MemoryVectorStore
from apexpilot.kernel.vector import (
    DimensionMismatchError,
    VectorHit,
    VectorRecord,
    VectorStore,
)

pytest.importorskip("chromadb", reason="需要 chromadb extras")


def _records() -> list[VectorRecord]:
    return [
        VectorRecord(id="a", vector=(1.0, 0.0, 0.0), meta={"doc_id": "d1"}),
        VectorRecord(id="b", vector=(0.0, 1.0, 0.0), meta={"doc_id": "d2"}),
        VectorRecord(id="c", vector=(0.7, 0.7, 0.0), meta={"doc_id": "d1"}),
    ]


@pytest.fixture
def store(tmp_path):
    return ChromaVectorStore(path=tmp_path / "chroma", dim=3)


class TestProtocol:
    def test_is_vector_store(self, store):
        assert isinstance(store, VectorStore)

    def test_path_expanded(self, tmp_path):
        store = ChromaVectorStore(path=tmp_path / "nested" / "dir")
        assert store.path == tmp_path / "nested" / "dir"
        assert store.path.is_dir()


class TestBasicOps:
    def test_upsert_and_count(self, store):
        assert store.upsert(_records()) == 3
        assert store.count() == 3

    def test_upsert_overwrites(self, store):
        store.upsert([VectorRecord(id="a", vector=(1.0, 0.0, 0.0))])
        store.upsert([VectorRecord(id="a", vector=(0.0, 1.0, 0.0))])
        assert store.count() == 1
        assert store.get("a").vector == (0.0, 1.0, 0.0)

    def test_upsert_empty(self, store):
        assert store.upsert([]) == 0
        assert store.count() == 0

    def test_delete_returns_real_count(self, store):
        store.upsert(_records())
        # b 不存在于删除列表、不存在 id 也不该算进返回值
        assert store.delete(["a", "not-exist"]) == 1
        assert store.count() == 2

    def test_delete_empty(self, store):
        assert store.delete([]) == 0

    def test_get_missing(self, store):
        assert store.get("nope") is None


class TestSearch:
    def test_orders_by_similarity(self, store):
        store.upsert(_records())
        hits = store.search((1.0, 0.0, 0.0), top_k=3)

        assert [hit.id for hit in hits] == ["a", "c", "b"]
        assert hits[0].score == pytest.approx(1.0)
        assert hits[-1].score == pytest.approx(0.0)

    def test_same_ranking_as_memory_store(self, store):
        """核心断言：两种实现的排序必须一模一样。"""
        memory = MemoryVectorStore(dim=3)
        memory.upsert(_records())
        store.upsert(_records())

        query = (0.8, 0.4, 0.1)
        chroma_hits = store.search(query, top_k=3)
        memory_hits = memory.search(query, top_k=3)

        assert [h.id for h in chroma_hits] == [h.id for h in memory_hits]
        assert [h.score for h in chroma_hits] == pytest.approx(
            [h.score for h in memory_hits], abs=1e-5
        )

    def test_where_filter(self, store):
        store.upsert(_records())
        hits = store.search((1.0, 0.0, 0.0), top_k=3, where={"doc_id": "d1"})

        assert {hit.id for hit in hits} == {"a", "c"}

    def test_top_k_truncates(self, store):
        store.upsert(_records())
        assert len(store.search((1.0, 0.0, 0.0), top_k=2)) == 2

    def test_invalid_top_k(self, store):
        with pytest.raises(ValueError, match="top_k 必须为正数"):
            store.search((1.0, 0.0, 0.0), top_k=0)

    def test_dim_mismatch_on_search(self, store):
        with pytest.raises(DimensionMismatchError):
            store.search((1.0, 0.0), top_k=1)


class TestDimGuard:
    def test_upsert_rejects_wrong_dim(self, store):
        with pytest.raises(DimensionMismatchError):
            store.upsert([VectorRecord(id="x", vector=(1.0, 0.0))])


class TestMetaDegradation:
    def test_complex_meta_serialized(self, store):
        """Chroma 只收标量 meta；list/dict/None 要能存进去而不是整批失败。"""
        store.upsert(
            [
                VectorRecord(
                    id="a",
                    vector=(1.0, 0.0, 0.0),
                    meta={"tags": ["x", "y"], "nested": {"k": 1}, "skip": None},
                )
            ]
        )
        meta = store.get("a").meta
        assert "'x'" in meta["tags"] or '"x"' in meta["tags"]
        assert "skip" not in meta


class TestPersistence:
    def test_reopen_reads_back(self, tmp_path):
        path = tmp_path / "persist"
        first = ChromaVectorStore(path=path, dim=3)
        first.upsert(_records())
        assert first.count() == 3

        second = ChromaVectorStore(path=path, dim=3)
        assert second.count() == 3
        assert second.get("a").vector == pytest.approx((1.0, 0.0, 0.0))

    def test_separate_collections(self, tmp_path):
        path = tmp_path / "multi"
        left = ChromaVectorStore(path=path, collection="left")
        right = ChromaVectorStore(path=path, collection="right")

        left.upsert([VectorRecord(id="a", vector=(1.0, 0.0, 0.0))])
        assert left.count() == 1
        assert right.count() == 0


class TestClientInjection:
    def test_injected_client(self):
        import chromadb

        store = ChromaVectorStore(client=chromadb.EphemeralClient())
        store.upsert([VectorRecord(id="a", vector=(1.0, 0.0, 0.0))])
        assert store.count() == 1
        assert store.path is None


class TestErrors:
    def test_invalid_dim(self):
        with pytest.raises(ValueError, match="dim 必须为正数"):
            ChromaVectorStore(dim=0)

    def test_empty_collection_name(self):
        with pytest.raises(ValueError, match="collection 不能为空"):
            ChromaVectorStore(collection="   ")


class TestClear:
    def test_clear_empties_collection(self, store):
        """clear 曾经用 delete(where={})，被 Chroma 拒（要求恰好一个操作符）。"""
        store.upsert(_records())
        store.clear()
        assert store.count() == 0

    def test_clear_on_empty_is_noop(self, store):
        store.clear()
        assert store.count() == 0

    def test_clear_keeps_collection_usable(self, store):
        store.upsert(_records())
        store.clear()
        store.upsert([VectorRecord(id="z", vector=(1.0, 0.0, 0.0))])
        assert store.count() == 1


class TestHitsShape:
    def test_returns_hits(self, store):
        store.upsert(_records())
        hits = store.search((1.0, 0.0, 0.0), top_k=1)
        assert isinstance(hits, tuple)
        assert isinstance(hits[0], VectorHit)
        assert hits[0].meta == {"doc_id": "d1"}
