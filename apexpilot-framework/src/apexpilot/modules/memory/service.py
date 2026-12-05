"""长期记忆编排：显式写入 + 两条召回路径。

**写入为什么是 async**：开启语义召回时，写完正文要算一句向量，而算向量是网络
调用。写成 sync 就只能要么阻塞事件循环、要么让向量入库变成懒惰（下次召回才补）
——后者会让刚写进去的记忆在第一次召回时凭空缺失。

**为什么不在 store 里做召回**：见 ``kernel/memory.py``。这里只负责编排：算向量、
写向量库、按 scope 过滤、回查正文。
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Tuple

from apexpilot.kernel import (
    EmbeddingProvider,
    MemoryEntry,
    MemoryError,
    MemoryHit,
    MemoryScope,
    MemoryStore,
    VectorRecord,
    VectorStore,
)

__all__ = ("MemoryService",)


class MemoryService:
    """记忆的门面。

    调用方只面对这一个对象，而不用关心「该走向量还是走字典」——那是它当下的意图
    （查询确定事实 vs 模糊回忆），不是两个不同的东西。
    """

    __slots__ = ("_embeddings", "_namespace", "_store", "_vectors")

    def __init__(
        self,
        store: MemoryStore,
        *,
        embeddings: EmbeddingProvider | None = None,
        vectors: VectorStore | None = None,
        namespace: str = "memory",
    ) -> None:
        if (embeddings is None) != (vectors is None):
            raise MemoryError(
                "embeddings 与 vectors 必须同时注入或同时省略：只给其中一个无法完成语义"
                "召回（算了向量没地方存，或存了向量算不出来）"
            )
        if not namespace or not str(namespace).strip():
            raise MemoryError(f"namespace 必须是非空字符串，当前为 {namespace!r}")
        self._store = store
        self._embeddings = embeddings
        self._vectors = vectors
        self._namespace = str(namespace).strip()

    @property
    def store(self) -> MemoryStore:
        return self._store

    @property
    def semantic_enabled(self) -> bool:
        """是否开启语义召回（注入了嵌入与向量库）。关掉不是错误配置，是降级。"""
        return self._embeddings is not None and self._vectors is not None

    # ------------------------------------------------------------------ 写入
    async def put(
        self,
        scope: MemoryScope,
        kind: str,
        key: str,
        value: Any,
        *,
        text: str | None = None,
        meta: Mapping[str, Any] | None = None,
        expected_version: int | None = None,
    ) -> MemoryEntry:
        """写入或覆盖一条记忆，并（可选）同步语义索引。

        顺序不能换：先写正文，再写向量。反过来会产生「向量库有一条、正文查不到」
        的孤儿——检索时能命中，回查时崩溃。代价是反向可能（有正文无向量），那
        只是语义召回漏掉这条，是降级而不是错误。
        """
        entry = MemoryEntry(
            scope=scope,
            kind=kind,
            key=key,
            value=value,
            text=text,
            meta=dict(meta or {}),
        )
        stored = self._store.put(entry, expected_version=expected_version)
        await self._sync_index(stored)
        return stored

    async def forget(self, scope: MemoryScope, kind: str, key: str) -> bool:
        """删除一条记忆及其语义索引。"""
        removed = self._store.delete(scope, kind, key)
        if self._vectors is not None:
            self._vectors.delete([_vector_id(self._namespace, scope, kind, key)])
        return removed

    # ------------------------------------------------------------------ 查询
    def get(self, scope: MemoryScope, kind: str, key: str) -> MemoryEntry | None:
        return self._store.get(scope, kind, key)

    def items(
        self,
        scope: MemoryScope,
        *,
        kind: str | None = None,
        limit: int = 100,
        prefix: str | None = None,
    ) -> Tuple[MemoryEntry, ...]:
        return self._store.list(scope, kind=kind, limit=limit, prefix=prefix)

    async def recall(
        self,
        query: str,
        scope: MemoryScope,
        *,
        kind: str | None = None,
        top_k: int = 5,
    ) -> Tuple[MemoryHit, ...]:
        """召回最相关的若干条。

        没注入嵌入时退化为子串匹配（不报错）——「没有嵌入模型」是合法配置，
        本地小工具就常常不要语义。
        """
        if not query or not str(query).strip():
            raise MemoryError("recall 的 query 不能为空：空查询会召回任意条目，那不是检索")
        if top_k <= 0:
            raise MemoryError(f"top_k 必须为正数，当前为 {top_k!r}")
        if not self.semantic_enabled:
            return self._recall_substring(str(query).strip(), scope, kind=kind, top_k=top_k)

        assert self._embeddings is not None and self._vectors is not None
        vectors = await self._embeddings.aembed([str(query).strip()])
        if not vectors:
            return ()

        # 多取 3 倍再过滤：向量库是平铺的、不认 scope。直接取 top_k 会返回
        # 隔壁主体的相似记忆——在多租户场景下那不是精度问题，是串数据。
        # where 已经先过滤一轮，下面的 meta 二次校验是防「后端声称支持却没实现」。
        candidates = self._vectors.search(
            vectors[0],
            top_k=top_k * 3,
            where={"scope_type": scope.type, "scope_id": scope.id},
        )
        hits: list[MemoryHit] = []
        for candidate in candidates:
            # 余弦 ≤ 0 表示正交或相反——它「不相关」，不是「相关性很低」。
            # 放进去只会让调用方拿到一堆噪声，还得自己再滤一遍。
            if candidate.score <= 0.0:
                continue
            meta = candidate.meta
            if meta.get("scope_type") != scope.type or meta.get("scope_id") != scope.id:
                continue
            candidate_kind = str(meta.get("kind", ""))
            candidate_key = str(meta.get("key", ""))
            if not candidate_kind or not candidate_key:
                continue
            if kind is not None and candidate_kind != kind:
                continue
            entry = self._store.get(scope, candidate_kind, candidate_key)
            if entry is None:
                # 孤儿索引：向量还在、正文已删。默默跳过——报错会让一次正常
                # 删除把之后的每次召回都搞崩
                continue
            hits.append(MemoryHit(entry=entry, score=candidate.score))
            if len(hits) >= top_k:
                break
        return tuple(hits)

    # ------------------------------------------------------------------ 内部
    async def _sync_index(self, entry: MemoryEntry) -> None:
        if self._vectors is None:
            return
        vector_id = entry.vector_id(self._namespace)
        if not entry.text:
            # 从「有 text」改成「没 text」时，旧向量必须删掉。不删的话这条会
            # 一直被语义召回命中，而回查到的正文已经不含那层意思了
            self._vectors.delete([vector_id])
            return
        if self._embeddings is None:
            return
        vectors = await self._embeddings.aembed([entry.text])
        if not vectors:
            return
        self._vectors.upsert(
            [
                VectorRecord(
                    id=vector_id,
                    vector=vectors[0],
                    meta={
                        "scope_type": entry.scope.type,
                        "scope_id": entry.scope.id,
                        "kind": entry.kind,
                        "key": entry.key,
                    },
                )
            ]
        )

    def _recall_substring(
        self,
        query: str,
        scope: MemoryScope,
        *,
        kind: str | None,
        top_k: int,
    ) -> Tuple[MemoryHit, ...]:
        # list 的默认上限未必够覆盖后再筛，所以多取一批
        candidates = self._store.list(scope, kind=kind, limit=max(top_k * 20, 200))
        needle = query.lower()
        hits: list[MemoryHit] = []
        for entry in candidates:
            haystack = entry.text or ""
            if not haystack:
                haystack = json.dumps(entry.value, ensure_ascii=False)
            if needle in haystack.lower():
                hits.append(MemoryHit(entry=entry, score=1.0))
            if len(hits) >= top_k:
                break
        return tuple(hits)


def _vector_id(namespace: str, scope: MemoryScope, kind: str, key: str) -> str:
    return f"{namespace}:{scope.type}:{scope.id}:{kind}:{key}"
