"""新增的四项 SDK 能力：AsyncMemoryStore 自动适配、digest、命名别名、SyncEmbeddingAdapter。

这组测试锁定的是 2026-12-07 审核后确认的四条改动：

- Q-1：``AsyncMemoryStore`` 协议 + ``MemoryService`` 按返回值自动 await
- Q-2：``MemoryService.digest(scope, max_per_kind=10)`` 分组截断
- D-04：``list`` / ``delete`` 与 ``items`` / ``forget`` 命名对齐
- D-08：``SyncEmbeddingAdapter`` 把同步嵌入实现接进 async 协议
"""

from __future__ import annotations

import asyncio

import pytest

from apexpilot.adapters.embedding import SyncEmbeddingAdapter
from apexpilot.kernel import MemoryEntry, MemoryError, MemoryScope
from apexpilot.kernel.embedding import EmbeddingError
from apexpilot.modules.memory import MemoryService

ALICE = MemoryScope("user", "alice")
BOB = MemoryScope("user", "bob")


def _stamp(entry: MemoryEntry, old: MemoryEntry | None) -> MemoryEntry:
    """模拟存储层写入：version 递增、created_at 保留首写时刻。"""
    return MemoryEntry(
        scope=entry.scope,
        kind=entry.kind,
        key=entry.key,
        value=entry.value,
        text=entry.text,
        meta=dict(entry.meta or {}),
        version=(old.version if old else 0) + 1,
        created_at=old.created_at if old else entry.created_at,
        updated_at=entry.updated_at,
        expires_at=entry.expires_at,
    )


class SyncStore:
    """同步实现（旧形态，必须继续可用）。"""

    def __init__(self) -> None:
        self._d: dict[tuple[str, str, str, str], MemoryEntry] = {}

    @staticmethod
    def _k(scope: MemoryScope, kind: str, key: str) -> tuple[str, str, str, str]:
        return (scope.type, scope.id, kind, key)

    def put(self, entry: MemoryEntry, *, expected_version: int | None = None) -> MemoryEntry:
        k = self._k(entry.scope, entry.kind, entry.key)
        stored = _stamp(entry, self._d.get(k))
        self._d[k] = stored
        return stored

    def get(self, scope: MemoryScope, kind: str, key: str) -> MemoryEntry | None:
        return self._d.get(self._k(scope, kind, key))

    def list(self, scope, *, kind=None, limit=100, prefix=None):
        hits = [
            e
            for (t, i, k, key), e in self._d.items()
            if t == scope.type
            and i == scope.id
            and (kind is None or k == kind)
            and (prefix is None or key.startswith(prefix))
        ]
        hits.sort(key=lambda e: e.updated_at, reverse=True)
        return tuple(hits[:limit])

    def delete(self, scope: MemoryScope, kind: str, key: str) -> bool:
        return self._d.pop(self._k(scope, kind, key), None) is not None


class AsyncStore:
    """异步实现（新形态）：四个方法都返回可等待对象。"""

    def __init__(self) -> None:
        self._inner = SyncStore()

    async def put(self, entry: MemoryEntry, *, expected_version: int | None = None) -> MemoryEntry:
        await asyncio.sleep(0)
        return self._inner.put(entry, expected_version=expected_version)

    async def get(self, scope: MemoryScope, kind: str, key: str) -> MemoryEntry | None:
        await asyncio.sleep(0)
        return self._inner.get(scope, kind, key)

    async def list(self, scope, *, kind=None, limit=100, prefix=None):
        await asyncio.sleep(0)
        return self._inner.list(scope, kind=kind, limit=limit, prefix=prefix)

    async def delete(self, scope: MemoryScope, kind: str, key: str) -> bool:
        await asyncio.sleep(0)
        return self._inner.delete(scope, kind, key)


# ---------------------------------------------------------------- Q-1 异步存储


async def test_async_store_works_without_any_declaration() -> None:
    """异步 store 不继承 AsyncMemoryStore 也能用：只要方法返回可等待对象。"""
    svc = MemoryService(AsyncStore())

    await svc.put(ALICE, "fact", "k1", {"v": 1}, text="hello")
    entry = await svc.aget(ALICE, "fact", "k1")
    assert entry is not None
    assert entry.value == {"v": 1}

    assert len(await svc.aitems(ALICE)) == 1
    assert await svc.delete(ALICE, "fact", "k1") is True
    assert await svc.aget(ALICE, "fact", "k1") is None


async def test_async_store_version_increments() -> None:
    svc = MemoryService(AsyncStore())
    first = await svc.put(ALICE, "fact", "k", {"v": 1})
    second = await svc.put(ALICE, "fact", "k", {"v": 2})
    assert first.version == 1
    assert second.version == 2


async def test_sync_api_fails_fast_on_async_store() -> None:
    """同步 API 遇到异步 store 必须报错，而不是把一个 coroutine 当值返回。"""
    svc = MemoryService(AsyncStore())
    await svc.put(ALICE, "fact", "k1", {"v": 1})

    with pytest.raises(MemoryError, match="异步实现"):
        svc.get(ALICE, "fact", "k1")
    with pytest.raises(MemoryError, match="异步实现"):
        svc.items(ALICE)
    with pytest.raises(MemoryError, match="异步实现"):
        svc.purge_expired(ALICE)


async def test_sync_store_still_supports_sync_api() -> None:
    """同步 store 一切照旧——这次改动不能破坏 0.1.0 的用法。"""
    svc = MemoryService(SyncStore())
    await svc.put(ALICE, "fact", "k1", {"v": 1})

    assert svc.get(ALICE, "fact", "k1") is not None
    assert len(svc.items(ALICE)) == 1
    assert len(svc.list(ALICE)) == 1  # D-04 别名
    assert svc.purge_expired(ALICE) == 0


async def test_aprge_expired_works_on_both_stores() -> None:
    for store in (SyncStore(), AsyncStore()):
        svc = MemoryService(store)
        await svc.put(ALICE, "event", "temp", {"v": 1}, ttl=0.01)
        await asyncio.sleep(0.05)
        assert await svc.apurge_expired(ALICE) == 1


# ---------------------------------------------------------------- Q-2 digest


async def test_digest_groups_by_kind_and_truncates() -> None:
    svc = MemoryService(SyncStore())
    for i in range(15):
        await svc.put(ALICE, "fact", f"f{i}", {"i": i})
    for i in range(3):
        await svc.put(ALICE, "preference", f"p{i}", {"i": i})

    grouped = svc.digest(ALICE, max_per_kind=10)
    assert set(grouped) == {"fact", "preference"}
    assert len(grouped["fact"]) == 10
    assert len(grouped["preference"]) == 3
    assert all(isinstance(e, MemoryEntry) for e in grouped["fact"])


async def test_digest_respects_kind_boundary() -> None:
    """不同 scope 的记忆不能串进同一组。"""
    svc = MemoryService(SyncStore())
    await svc.put(ALICE, "fact", "a1", {"v": 1})
    await svc.put(BOB, "fact", "b1", {"v": 2})

    assert len(svc.digest(ALICE)["fact"]) == 1
    assert svc.digest(ALICE)["fact"][0].value == {"v": 1}


async def test_digest_merges_multiple_scopes_in_order() -> None:
    svc = MemoryService(SyncStore())
    await svc.put(ALICE, "preference", "p1", {"v": "alice"})
    await svc.put(BOB, "preference", "p2", {"v": "bob"})

    grouped = svc.digest([ALICE, BOB])
    assert [e.value["v"] for e in grouped["preference"]] == ["alice", "bob"]


async def test_digest_rejects_non_positive_limit() -> None:
    svc = MemoryService(SyncStore())
    with pytest.raises(MemoryError, match="max_per_kind"):
        svc.digest(ALICE, max_per_kind=0)


# ---------------------------------------------------------------- D-04 命名


async def test_list_and_delete_are_aliases() -> None:
    svc = MemoryService(SyncStore())
    await svc.put(ALICE, "fact", "k", {"v": 1})

    assert [e.key for e in svc.list(ALICE)] == [e.key for e in svc.items(ALICE)]
    assert await svc.delete(ALICE, "fact", "k") is True
    assert await svc.forget(ALICE, "fact", "k") is False


# ---------------------------------------------------------------- D-08 嵌入适配


class _SyncEmbed:
    dim = 3
    model_id = "sync-emb-v1"

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[float(len(t)), 1.0, 2.0] for t in texts]


async def test_sync_adapter_wraps_batch_provider() -> None:
    adapter = SyncEmbeddingAdapter(_SyncEmbed())
    out = await adapter.aembed(["a", "bb"])

    assert out == ((1.0, 1.0, 2.0), (2.0, 1.0, 2.0))
    assert adapter.dim == 3
    assert adapter.model_id == "sync-emb-v1"


async def test_sync_adapter_empty_input() -> None:
    adapter = SyncEmbeddingAdapter(_SyncEmbed())
    assert await adapter.aembed([]) == ()


async def test_sync_adapter_handles_single_only_provider() -> None:
    class Single:
        dim = 2

        def embed_query(self, text: str) -> list[float]:
            return [float(len(text)), 0.0]

    adapter = SyncEmbeddingAdapter(Single())
    assert await adapter.aembed(["a", "bbb"]) == ((1.0, 0.0), (3.0, 0.0))


async def test_sync_adapter_rejects_count_mismatch() -> None:
    """条数不一致必须炸：少一条会让 chunk 与向量错位，检索时搜到别的段落。"""

    class Bad:
        dim = 3

        def embed_documents(self, texts):
            return [[1.0, 2.0, 3.0]]  # 输入 2 条却只返回 1 条

    with pytest.raises(EmbeddingError, match="条数"):
        await SyncEmbeddingAdapter(Bad()).aembed(["a", "bb"])


async def test_sync_adapter_rejects_no_usable_method() -> None:
    class Nothing:
        dim = 1

    with pytest.raises(EmbeddingError, match="无法适配"):
        SyncEmbeddingAdapter(Nothing())


async def test_sync_adapter_falls_back_to_class_name_for_model_id() -> None:
    class Anonymous:
        dim = 1

        def embed(self, texts):
            return [[0.0] for _ in texts]

    adapter = SyncEmbeddingAdapter(Anonymous())
    assert "Anonymous" in adapter.model_id
