"""记忆的 TTL 与跨 scope 检索。

重点守卫四件事（对应「能力迁移总览」§5-5 的门禁）：

1. **过期即不可见**：``get`` 返回 ``None``，``items`` / ``recall`` 不返回；
2. **不可见 ≠ 已删除**：过期条目仍在库里，只有 ``purge_expired`` 才真删——
   一次读取顺带删数据会让人排查时对不上帐；
3. **跨 scope 召回**要合并后统一截断，而不是各取 top_k 直接拼接；
4. **ttl 边界**：0 / 负数 / bool / 非法类型必须报错，不能静默变成「立刻过期」
   或「永不过期」。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from apexpilot.adapters.memory import InMemoryStore
from apexpilot.kernel import MemoryEntry, MemoryError, MemoryInvalidError, MemoryScope
from apexpilot.modules.memory import MemoryService

ALICE = MemoryScope("user", "alice")
BOB = MemoryScope("user", "bob")
THREAD = MemoryScope("thread", "t-1")


@pytest.fixture()
def service() -> MemoryService:
    return MemoryService(InMemoryStore())


def _past(seconds: float = 60) -> datetime:
    return datetime.now(timezone.utc) - timedelta(seconds=seconds)


# ------------------------------------------------------------------ TTL 写入


async def test_put_without_ttl_never_expires(service: MemoryService) -> None:
    entry = await service.put(ALICE, "profile", "name", {"v": "Alice"})
    assert entry.expires_at is None
    assert entry.is_expired() is False


async def test_put_with_ttl_sets_expiry(service: MemoryService) -> None:
    entry = await service.put(ALICE, "tmp", "k", {"v": 1}, ttl=300)
    assert entry.expires_at is not None
    delta = entry.expires_at - datetime.now(timezone.utc)
    assert 290 < delta.total_seconds() <= 300


async def test_put_accepts_timedelta(service: MemoryService) -> None:
    entry = await service.put(ALICE, "tmp", "k", {"v": 1}, ttl=timedelta(minutes=5))
    assert entry.expires_at is not None
    assert not entry.is_expired()


@pytest.mark.parametrize("bad", [0, -1, -0.5, True, False, "300", object()])
async def test_invalid_ttl_rejected(service: MemoryService, bad: object) -> None:
    """0/负数会让条目一写入就过期；bool 是 int 子类，不拦会静默变成 1 秒。"""
    with pytest.raises(MemoryError, match="ttl"):
        await service.put(ALICE, "tmp", "k", {"v": 1}, ttl=bad)  # type: ignore[arg-type]


def test_expires_at_type_is_validated() -> None:
    with pytest.raises(MemoryInvalidError, match="expires_at"):
        MemoryEntry(
            scope=ALICE, kind="k", key="k", value={}, expires_at="2026-01-01"  # type: ignore[arg-type]
        )


# ------------------------------------------------------------------ 过期即不可见


def _seed_expired(service: MemoryService, scope: MemoryScope) -> MemoryEntry:
    """直接往 store 塞一条已过期条目（不经 put，避免 ttl 只能给正数）。"""
    entry = MemoryEntry(
        scope=scope, kind="tmp", key="old", value={"v": "stale"}, expires_at=_past()
    )
    return service.store.put(entry)


def test_expired_entry_invisible_to_get(service: MemoryService) -> None:
    _seed_expired(service, ALICE)
    assert service.get(ALICE, "tmp", "old") is None


def test_expired_entry_invisible_to_items(service: MemoryService) -> None:
    _seed_expired(service, ALICE)
    service.store.put(MemoryEntry(scope=ALICE, kind="tmp", key="fresh", value={"v": 1}))
    keys = {e.key for e in service.items(ALICE)}
    assert "old" not in keys
    assert "fresh" in keys


async def test_expired_entry_invisible_to_recall(service: MemoryService) -> None:
    _seed_expired(service, ALICE)
    hits = await service.recall("stale", ALICE)
    assert all(hit.entry.key != "old" for hit in hits)


async def test_expired_entry_still_physically_present(service: MemoryService) -> None:
    """不可见 ≠ 已删除：这是 purge 存在的理由。"""
    _seed_expired(service, ALICE)
    raw = service.store.get(ALICE, "tmp", "old")
    assert raw is not None
    assert raw.is_expired()


# ------------------------------------------------------------------ purge


def test_purge_expired_removes_only_expired(service: MemoryService) -> None:
    _seed_expired(service, ALICE)
    service.store.put(MemoryEntry(scope=ALICE, kind="tmp", key="fresh", value={"v": 1}))
    removed = service.purge_expired(ALICE)
    assert removed == 1
    assert service.store.get(ALICE, "tmp", "old") is None
    assert service.store.get(ALICE, "tmp", "fresh") is not None


def test_purge_expired_accepts_scope_list(service: MemoryService) -> None:
    _seed_expired(service, ALICE)
    _seed_expired(service, BOB)
    assert service.purge_expired([ALICE, BOB]) == 2


def test_purge_expired_ignores_other_scopes(service: MemoryService) -> None:
    _seed_expired(service, ALICE)
    _seed_expired(service, BOB)
    assert service.purge_expired(ALICE) == 1
    assert service.store.get(BOB, "tmp", "old") is not None


def test_empty_scope_sequence_rejected(service: MemoryService) -> None:
    with pytest.raises(MemoryError, match="空序列"):
        service.purge_expired([])


# ------------------------------------------------------------------ 跨 scope 召回


async def test_recall_across_scopes_merges(service: MemoryService) -> None:
    await service.put(ALICE, "pref", "tone", {"v": "简洁"}, text="回答要简洁")
    await service.put(THREAD, "ctx", "topic", {"v": "迁移"}, text="正在聊迁移")
    hits = await service.recall("简洁", [ALICE, THREAD], top_k=5)
    assert any(hit.entry.key == "tone" for hit in hits)


async def test_recall_across_scopes_truncates_globally(service: MemoryService) -> None:
    """两个 scope 各有命中时，返回数不得超过 top_k（不是各取 top_k 再拼）。"""
    for i in range(3):
        await service.put(ALICE, "pref", f"a{i}", {"v": i}, text="共同关键词 alpha")
        await service.put(THREAD, "pref", f"t{i}", {"v": i}, text="共同关键词 alpha")
    hits = await service.recall("alpha", [ALICE, THREAD], top_k=2)
    assert len(hits) == 2


async def test_recall_single_scope_still_works(service: MemoryService) -> None:
    await service.put(ALICE, "pref", "tone", {"v": "简洁"}, text="回答要简洁")
    hits = await service.recall("简洁", ALICE)
    assert len(hits) == 1


async def test_recall_does_not_leak_other_scopes(service: MemoryService) -> None:
    await service.put(ALICE, "pref", "only-a", {"v": 1}, text="alice 的秘密")
    hits = await service.recall("秘密", BOB)
    assert hits == ()


async def test_recall_rejects_empty_scope_list(service: MemoryService) -> None:
    with pytest.raises(MemoryError, match="空序列"):
        await service.recall("x", [])


async def test_recall_rejects_bad_scope_element(service: MemoryService) -> None:
    with pytest.raises(MemoryError, match="非法元素"):
        await service.recall("x", [ALICE, "not-a-scope"])  # type: ignore[list-item]


# ------------------------------------------------------------------ 时区容错


def test_naive_expiry_is_treated_as_utc() -> None:
    """配置里读出来的 expires_at 常是 naive，不能因此崩掉整次读取。

    约定是 **naive 一律按 UTC 解释**（与库里存储口径一致），所以这里必须构造
    一个「naive 的 UTC 时间」，不能用 ``datetime.now()``——那拿到的是本地时间，
    在东八区会差 8 小时，测试会随机器时区飘。
    """
    naive_utc_now = datetime.now(timezone.utc).replace(tzinfo=None)
    entry = MemoryEntry(
        scope=ALICE,
        kind="k",
        key="k",
        value={},
        expires_at=naive_utc_now - timedelta(hours=1),  # naive，按 UTC 解释
    )
    assert entry.is_expired() is True


def test_aware_expiry_future_not_expired() -> None:
    entry = MemoryEntry(
        scope=ALICE, kind="k", key="k", value={}, expires_at=_past(-3600)
    )
    assert entry.is_expired() is False
