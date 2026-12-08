"""长期记忆测试。逐条对应规格 §9 的 25 项。

存储层用参数化一次跑两遍（内存版 + 真实 sqlite 驱动），因为「两个实现行为一致」
是规格里的显式要求——分开写两套测试，迟早会漏掉某一版的分支。

语义召回用可控嵌入（``FixedEmbedding`` 查表）而不是哈希嵌入：那会把「召回逻辑对
不对」和「哈希嵌入像不像」两件事混在一起，失败时分不清是谁的问题。
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Dict, Sequence, Tuple

import pytest

from apexpilot.adapters.embedding import HashingEmbedding
from apexpilot.adapters.memory import InMemoryStore, SqlMemoryStore
from apexpilot.adapters.vector import MemoryVectorStore
from apexpilot.kernel import (
    MemoryEntry,
    MemoryError,
    MemoryInvalidError,
    MemoryScope,
    StaleMemoryError,
)
from apexpilot.modules.memory import MANIFEST, MemoryService, make_tools
from sqlite_support import SqliteRelationalStore

ALICE = MemoryScope("user", "alice")
BOB = MemoryScope("user", "bob")
ACME = MemoryScope("tenant", "acme")


# ---------------------------------------------------------------- 夹具与桩


@pytest.fixture(params=["memory", "sql"])
def store(request: pytest.FixtureRequest) -> Any:
    """两种存储实现跑同一组用例（规格 #21）。"""
    if request.param == "memory":
        return InMemoryStore()
    return SqlMemoryStore(SqliteRelationalStore(), table_prefix="t")


def make_entry(
    scope: MemoryScope = ALICE,
    kind: str = "fact",
    key: str = "k",
    value: Any = None,
    text: str | None = None,
) -> MemoryEntry:
    return MemoryEntry(
        scope=scope,
        kind=kind,
        key=key,
        value={"v": 1} if value is None else value,
        text=text,
    )


class FixedEmbedding:
    """按文本查表返回固定向量；未命中返回 ``default``。"""

    def __init__(
        self,
        table: Dict[str, Tuple[float, ...]],
        default: Tuple[float, ...] = (0.0, 0.0, 1.0),
    ) -> None:
        self._table = table
        self._default = default

    async def aembed(self, texts: Sequence[str]) -> Tuple[Tuple[float, ...], ...]:
        return tuple(self._table.get(text, self._default) for text in texts)


def semantic_service() -> Tuple[MemoryService, MemoryVectorStore]:
    """杭州/工程师两句话完全正交，查询与杭州重合——召回结果可以精确断言。

    查询向量用 ``(1, 0, 0)`` 而不是 ``(0.9, 0.1, 0)``：后者与工程师的
    ``(0, 1, 0)`` 点积不为零，余弦约 0.11，就测不到「正交被丢弃」这条了。
    """
    vectors = MemoryVectorStore()
    service = MemoryService(
        InMemoryStore(),
        embeddings=FixedEmbedding(
            {
                "用户住在杭州": (1.0, 0.0, 0.0),
                "用户是后端工程师": (0.0, 1.0, 0.0),
                "住在哪里": (1.0, 0.0, 0.0),
            }
        ),
        vectors=vectors,
    )
    return service, vectors


# ---------------------------------------------------------------- 存储层：写与读


async def test_put_get_roundtrip(store: Any) -> None:
    """规格 #1：往返逐字段一致，首次写入 version=1。"""
    stored = store.put(make_entry(value={"city": "杭州"}, text="用户住在杭州"))
    assert stored.version == 1

    loaded = store.get(ALICE, "fact", "k")
    assert loaded is not None
    assert loaded.value == {"city": "杭州"}
    assert loaded.text == "用户住在杭州"
    assert loaded.scope == ALICE
    assert loaded.kind == "fact"
    assert loaded.key == "k"
    assert loaded.version == 1


async def test_put_overwrites_and_bumps_version(store: Any) -> None:
    """规格 #2：同 key 二次写入是覆盖，version 递增，created_at 保留。"""
    first = store.put(make_entry(value={"v": "python"}))
    second = store.put(make_entry(value={"v": "rust"}))

    assert second.version == 2
    assert store.get(ALICE, "fact", "k").value == {"v": "rust"}  # type: ignore[union-attr]
    assert store.count(ALICE) == 1, "覆盖不应产生第二条"
    assert second.created_at == first.created_at, "created_at 是首次写入时间，不该被刷"
    assert second.updated_at >= first.updated_at


async def test_scope_isolation(store: Any) -> None:
    """规格 #3：不同 scope 同 kind/key 互不可见。"""
    store.put(make_entry(scope=ALICE, value={"who": "alice"}))
    store.put(make_entry(scope=BOB, value={"who": "bob"}))

    assert store.get(ALICE, "fact", "k").value == {"who": "alice"}  # type: ignore[union-attr]
    assert store.get(BOB, "fact", "k").value == {"who": "bob"}  # type: ignore[union-attr]
    assert store.get(ACME, "fact", "k") is None
    assert store.count(ALICE) == 1 and store.count(BOB) == 1


async def test_kind_isolation(store: Any) -> None:
    """规格 #4：不同 kind 同 key 互不干扰。"""
    store.put(make_entry(kind="fact", value={"v": 1}))
    store.put(make_entry(kind="preference", value={"v": 2}))

    assert store.get(ALICE, "fact", "k").value == {"v": 1}  # type: ignore[union-attr]
    assert store.get(ALICE, "preference", "k").value == {"v": 2}  # type: ignore[union-attr]


# ---------------------------------------------------------------- 存储层：乐观锁


async def test_stale_version_rejected(store: Any) -> None:
    """规格 #5：expected_version 不符抛错，且原值不变。"""
    store.put(make_entry(value={"v": "python"}))

    with pytest.raises(StaleMemoryError) as excinfo:
        store.put(make_entry(value={"v": "rust"}), expected_version=99)

    assert excinfo.value.expected == 99
    assert excinfo.value.actual == 1
    assert store.get(ALICE, "fact", "k").value == {"v": "python"}  # type: ignore[union-attr]


async def test_matching_version_accepted(store: Any) -> None:
    """规格 #6：版本相符则成功，version+1。"""
    store.put(make_entry(value={"v": "python"}))
    second = store.put(make_entry(value={"v": "rust"}), expected_version=1)

    assert second.version == 2
    assert store.get(ALICE, "fact", "k").value == {"v": "rust"}  # type: ignore[union-attr]


async def test_expected_version_on_missing_entry(store: Any) -> None:
    """对着不存在的条目做乐观锁写入：actual 报 0，而不是「不存在」这种模糊话。"""
    with pytest.raises(StaleMemoryError) as excinfo:
        store.put(make_entry(), expected_version=1)
    assert excinfo.value.actual == 0


# ---------------------------------------------------------------- 存储层：校验与列表


async def test_invalid_value_rejected(store: Any) -> None:
    """规格 #7：不可 JSON 序列化的 value 在构造时就炸，不等落库。"""
    with pytest.raises(MemoryInvalidError):
        make_entry(value=object())

    with pytest.raises(MemoryInvalidError):
        make_entry(value={"when": {1, 2, 3}})  # set 不可序列化


async def test_scope_and_key_validation() -> None:
    # 契约（2026-12-07 起）：scope.type 不限定具体取值，只校验命名格式。
    # 分域粒度是业务概念，框架不该枚举——宿主需要 project / binding / agent /
    # user_agent / session 这类更细的层级，硬编码白名单会让框架绑死宿主的业务模型。
    assert MemoryScope("project", "x").type == "project"
    assert MemoryScope("user_agent", "x").type == "user_agent"
    assert MemoryScope("session", "x").type == "session"
    # 但格式必须站得住：大写、空格、空串、连字符、数字开头都拒
    for bad in ("Galaxy", "my scope", "", "user-agent", "1user"):
        with pytest.raises(MemoryInvalidError):
            MemoryScope(bad, "x")
    with pytest.raises(MemoryInvalidError):
        MemoryScope("user", "  ")
    with pytest.raises(MemoryInvalidError):
        MemoryEntry(scope=ALICE, kind="", key="k", value={})
    with pytest.raises(MemoryInvalidError):
        MemoryEntry(scope=ALICE, kind="fact", key="", value={})
    with pytest.raises(MemoryInvalidError):
        MemoryEntry(scope=ALICE, kind="fact", key="k", value={}, version=-1)


async def test_list_filter_by_kind(store: Any) -> None:
    """规格 #8。"""
    store.put(make_entry(kind="fact", key="a"))
    store.put(make_entry(kind="fact", key="b"))
    store.put(make_entry(kind="preference", key="c"))

    facts = store.list(ALICE, kind="fact")
    assert {item.key for item in facts} == {"a", "b"}


async def test_list_filter_by_prefix(store: Any) -> None:
    """规格 #9。前缀里的 % 和 _ 是字面字符，不能当通配符。"""
    store.put(make_entry(key="user_1"))
    store.put(make_entry(key="userX1"))
    store.put(make_entry(key="other"))

    hits = store.list(ALICE, prefix="user_")
    assert {item.key for item in hits} == {"user_1"}, "下划线不该被当成通配符"


async def test_list_limit(store: Any) -> None:
    """规格 #10。"""
    for index in range(5):
        store.put(make_entry(key=f"k{index}"))

    assert len(store.list(ALICE, limit=3)) == 3
    with pytest.raises(ValueError):
        store.list(ALICE, limit=0)


async def test_list_orders_recent_first(store: Any) -> None:
    store.put(make_entry(key="old"))
    store.put(make_entry(key="new"))

    keys = [item.key for item in store.list(ALICE)]
    assert keys[0] == "new", "最近更新的排前面"


# ---------------------------------------------------------------- 存储层：删除


async def test_delete_existing(store: Any) -> None:
    """规格 #11。"""
    store.put(make_entry())
    assert store.delete(ALICE, "fact", "k") is True
    assert store.get(ALICE, "fact", "k") is None


async def test_delete_missing(store: Any) -> None:
    """规格 #12：删不存在的返回 False，不抛错。"""
    assert store.delete(ALICE, "fact", "nope") is False


# ---------------------------------------------------------------- 召回：降级


async def test_recall_substring_fallback() -> None:
    """规格 #13：没注入嵌入时退化为子串匹配，score 为 1.0。"""
    service = MemoryService(InMemoryStore())
    assert service.semantic_enabled is False
    await service.put(ALICE, "preference", "lang", {"v": "python"}, text="用户偏好 Python")
    await service.put(ALICE, "preference", "city", {"v": "杭州"}, text="用户住在杭州")

    hits = await service.recall("Python", ALICE)
    assert [hit.entry.key for hit in hits] == ["lang"]
    assert hits[0].score == 1.0


async def test_recall_substring_no_match() -> None:
    """规格 #14：无命中返回空元组，不抛错。"""
    service = MemoryService(InMemoryStore())
    await service.put(ALICE, "preference", "lang", {"v": "python"}, text="用户偏好 Python")

    assert await service.recall("完全不相关的东西", ALICE) == ()


async def test_recall_falls_back_to_value_when_text_missing() -> None:
    """没有 text 时用 value 的 JSON 文本兜底——否则这类条目永远搜不到。"""
    service = MemoryService(InMemoryStore())
    await service.put(ALICE, "fact", "city", {"city": "杭州"})

    hits = await service.recall("杭州", ALICE)
    assert [hit.entry.key for hit in hits] == ["city"]


async def test_empty_query_rejected() -> None:
    """空查询会召任意条目，那不是检索。"""
    service = MemoryService(InMemoryStore())
    with pytest.raises(MemoryError):
        await service.recall("   ", ALICE)


# ---------------------------------------------------------------- 召回：语义


async def test_recall_semantic() -> None:
    """规格 #15：语义命中，score ∈ (0,1]。"""
    service, _ = semantic_service()
    await service.put(ALICE, "fact", "city", {"city": "杭州"}, text="用户住在杭州")
    await service.put(ALICE, "fact", "job", {"job": "后端"}, text="用户是后端工程师")

    hits = await service.recall("住在哪里", ALICE, top_k=2)
    assert hits[0].entry.key == "city"
    assert 0.0 < hits[0].score <= 1.0


async def test_recall_scope_isolation() -> None:
    """规格 #16：别的 scope 的记忆不返回——多租户下这是串数据。

    两侧写入完全相同的文本（所以向量完全相同），唯一能区分它们的就是 scope。
    这样才真正测到隔离，而不是「相似度刚好不同所以没串」。
    """
    service, _ = semantic_service()
    await service.put(ALICE, "fact", "city", {"city": "杭州"}, text="用户住在杭州")
    await service.put(BOB, "fact", "city", {"city": "杭州"}, text="用户住在杭州")

    hits = await service.recall("住在哪里", BOB, top_k=5)
    assert hits, "bob 自己有同主题记忆，不该召回为空"
    assert all(hit.entry.scope == BOB for hit in hits)
    assert len(hits) == 1, "只该拿到 bob 自己那一条"


async def test_recall_kind_filter() -> None:
    """规格 #17。"""
    service, _ = semantic_service()
    await service.put(ALICE, "fact", "city", {"city": "杭州"}, text="用户住在杭州")
    await service.put(ALICE, "preference", "home", {"city": "杭州"}, text="用户住在杭州")

    hits = await service.recall("住在哪里", ALICE, kind="preference")
    assert [hit.entry.key for hit in hits] == ["home"]


async def test_recall_drops_zero_score() -> None:
    """余弦 0 是「正交」不是「相关性很低」——返回它只是噪声。"""
    service, _ = semantic_service()
    await service.put(ALICE, "fact", "city", {"city": "杭州"}, text="用户住在杭州")
    await service.put(ALICE, "fact", "job", {"job": "后端"}, text="用户是后端工程师")

    hits = await service.recall("住在哪里", ALICE, top_k=10)
    assert [hit.entry.key for hit in hits] == ["city"], "正交的 job 不该出现"


async def test_recall_skips_orphan_vector() -> None:
    """向量还在、正文已删：跳过而不是崩。报错会让一次正常删除毁掉之后所有召回。"""
    service, vectors = semantic_service()
    await service.put(ALICE, "fact", "city", {"city": "杭州"}, text="用户住在杭州")
    entry = service.get(ALICE, "fact", "city")
    assert entry is not None

    # 绕过 forget 直接删正文，模拟索引残留
    service.store.delete(ALICE, "fact", "city")
    assert vectors.count() == 1

    assert await service.recall("住在哪里", ALICE) == ()


# ---------------------------------------------------------------- 语义索引同步


async def test_vector_id_shape() -> None:
    """规格 #18：id 里带 namespace 与 scope，召回才能按前缀/等值预过滤。"""
    entry = make_entry(scope=ALICE, kind="fact", key="city")
    assert entry.vector_id() == "memory:user:alice:fact:city"
    assert entry.vector_id("t1") == "t1:user:alice:fact:city"


async def test_put_writes_vector() -> None:
    """规格 #19：写一条记忆，向量库多一条。"""
    service, vectors = semantic_service()
    await service.put(ALICE, "fact", "city", {"city": "杭州"}, text="用户住在杭州")

    assert vectors.count() == 1
    record = vectors.get("memory:user:alice:fact:city")
    assert record is not None
    assert record.meta["scope_id"] == "alice"
    assert record.meta["kind"] == "fact"
    assert record.meta["key"] == "city"


async def test_put_overwrite_does_not_duplicate_vector() -> None:
    """规格 #20：覆盖不新增向量，只替换。"""
    service, vectors = semantic_service()
    await service.put(ALICE, "fact", "city", {"city": "杭州"}, text="用户住在杭州")
    await service.put(ALICE, "fact", "city", {"city": "上海"}, text="用户住在杭州")

    assert vectors.count() == 1
    assert vectors.get("memory:user:alice:fact:city").meta["key"] == "city"  # type: ignore[union-attr]


async def test_put_without_text_skips_vector() -> None:
    """规格 #23：没有 text 就不写向量（这类条目只走精确取回）。"""
    service, vectors = semantic_service()
    await service.put(ALICE, "fact", "city", {"city": "杭州"})

    assert vectors.count() == 0
    assert service.get(ALICE, "fact", "city") is not None


async def test_text_to_none_removes_stale_vector() -> None:
    """从「有 text」改成「没 text」时旧向量必须删——否则它会一直被召回命中。"""
    service, vectors = semantic_service()
    await service.put(ALICE, "fact", "city", {"city": "杭州"}, text="用户住在杭州")
    assert vectors.count() == 1

    await service.put(ALICE, "fact", "city", {"city": "杭州"}, text=None)
    assert vectors.count() == 0


async def test_forget_removes_vector() -> None:
    service, vectors = semantic_service()
    await service.put(ALICE, "fact", "city", {"city": "杭州"}, text="用户住在杭州")

    assert await service.forget(ALICE, "fact", "city") is True
    assert vectors.count() == 0
    assert service.get(ALICE, "fact", "city") is None


async def test_service_requires_both_or_neither() -> None:
    """只给嵌入或只给向量库都无法完成语义召回，装配期就该失败。"""
    with pytest.raises(MemoryError):
        MemoryService(InMemoryStore(), embeddings=HashingEmbedding(dim=8))
    with pytest.raises(MemoryError):
        MemoryService(InMemoryStore(), vectors=MemoryVectorStore())


async def test_end_to_end_with_hashing() -> None:
    """真实链路：哈希嵌入 + 内存向量库，中文查询能召回同主题条目。"""
    service = MemoryService(
        InMemoryStore(),
        embeddings=HashingEmbedding(dim=256),
        vectors=MemoryVectorStore(),
    )
    await service.put(ALICE, "fact", "city", {"city": "杭州"}, text="用户住在杭州")
    await service.put(ALICE, "fact", "pet", {"pet": "猫"}, text="用户养了一只猫")

    hits = await service.recall("用户住在杭州", ALICE, top_k=2)
    assert hits, "同一条文本必须能召回自己"
    assert hits[0].entry.key == "city"


# ---------------------------------------------------------------- 模块自描述与工具


async def test_manifest() -> None:
    """规格 #24。"""
    assert MANIFEST.id == "memory"
    assert MANIFEST.provides == ("memory.remember", "memory.recall")
    assert MANIFEST.enabled_by_default is False


async def test_tools_schema() -> None:
    """规格 #25：两个工具的参数 schema 正确。"""
    service = MemoryService(InMemoryStore())
    tools = make_tools(service)
    by_id = {spec.id: spec for spec in tools}

    assert set(by_id) == {"module:memory.remember", "module:memory.recall"}

    remember = by_id["module:memory.remember"]
    assert set(remember.parameters["properties"]) == {
        "scope_type",
        "scope_id",
        "kind",
        "key",
        "value_json",
        "text",
    }
    assert set(remember.parameters["required"]) == {
        "scope_type",
        "scope_id",
        "kind",
        "key",
        "value_json",
    }

    recall = by_id["module:memory.recall"]
    assert set(recall.parameters["properties"]) == {
        "scope_type",
        "scope_id",
        "query",
        "kind",
        "top_k",
    }


async def test_tool_remember_and_recall_roundtrip() -> None:
    """工具不只是有 schema：真的调用一遍，确认它接到 service 上。"""
    service = MemoryService(InMemoryStore())
    tools = {spec.id: spec for spec in make_tools(service)}

    result = await tools["module:memory.remember"].ainvoke(
        {
            "scope_type": "user",
            "scope_id": "alice",
            "kind": "preference",
            "key": "lang",
            "value_json": '{"v": "python"}',
            "text": "用户偏好 Python",
        }
    )
    assert result.ok is True, result.error
    assert result.value == {"kind": "preference", "key": "lang", "version": 1}

    recalled = await tools["module:memory.recall"].ainvoke(
        {"scope_type": "user", "scope_id": "alice", "query": "Python"}
    )
    assert recalled.ok is True, recalled.error
    assert recalled.value["hits"][0]["key"] == "lang"


async def test_tool_remember_rejects_bad_json() -> None:
    service = MemoryService(InMemoryStore())
    tools = {spec.id: spec for spec in make_tools(service)}

    result = await tools["module:memory.remember"].ainvoke(
        {
            "scope_type": "user",
            "scope_id": "alice",
            "kind": "fact",
            "key": "bad",
            "value_json": "{not json}",
        }
    )
    assert result.ok is False
    assert "JSON" in (result.error or "")


# ---------------------------------------------------------------- 存储实现一致性


async def test_sql_and_memory_agree_on_metadata() -> None:
    """SQL 版必须把 meta / text / version / 时间戳原样带回来，不能只剩主键和 value。"""
    sql_store = SqlMemoryStore(SqliteRelationalStore(), table_prefix="t")
    entry = replace(
        make_entry(value={"city": "杭州"}, text="用户住在杭州"),
        meta={"source": "chat", "confidence": 0.9},
    )
    sql_store.put(entry)

    loaded = sql_store.get(ALICE, "fact", "k")
    assert loaded is not None
    assert loaded.meta == {"source": "chat", "confidence": 0.9}
    assert loaded.text == "用户住在杭州"
    assert loaded.version == 1
    assert loaded.created_at.tzinfo is not None, "时间戳必须带时区，否则跨时区比较会错"
