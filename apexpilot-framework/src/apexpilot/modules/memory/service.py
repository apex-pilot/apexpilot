"""长期记忆编排：显式写入 + 两条召回路径。

**写入为什么是 async**：开启语义召回时，写完正文要算一句向量，而算向量是网络
调用。写成 sync 就只能要么阻塞事件循环、要么让向量入库变成懒惰（下次召回才补）
——后者会让刚写进去的记忆在第一次召回时凭空缺失。

**为什么不在 store 里做召回**：见 ``kernel/memory.py``。这里只负责编排：算向量、
写向量库、按 scope 过滤、回查正文。
"""

from __future__ import annotations

import inspect
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence, Tuple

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

    # ------------------------------------------------------------------ 内部
    async def _call(self, name: str, /, *args: Any, **kwargs: Any) -> Any:
        """调用 store 上的一个方法，**自动 await 异步实现**。

        用 ``inspect.isawaitable`` 探测返回值，而不是 ``isinstance(store,
        AsyncMemoryStore)``：宿主常把存储写成“同步方法内部返回 coroutine”的混合
        形态，类型检查会漏掉；而探测返回值对两种写法都成立。

        这也是为什么宿主**不需要**显式声明继承 ``AsyncMemoryStore``——只要能
        await 就能用。
        """
        try:
            fn = getattr(self._store, name)
        except AttributeError as exc:  # pragma: no cover - 实现方契约错误
            raise MemoryError(
                f"store 缺少 {name}() 方法：实现 MemoryStore 或 AsyncMemoryStore 的四个方法"
            ) from exc
        result = fn(*args, **kwargs)
        if inspect.isawaitable(result):
            return await result
        return result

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
        ttl: float | int | timedelta | None = None,
    ) -> MemoryEntry:
        """写入或覆盖一条记忆，并（可选）同步语义索引。

        顺序不能换：先写正文，再写向量。反过来会产生「向量库有一条、正文查不到」
        的孤儿——检索时能命中，回查时崩溃。代价是反向可能（有正文无向量），那
        只是语义召回漏掉这条，是降级而不是错误。

        ``ttl`` 给出存活时长（秒或 :class:`~datetime.timedelta`）。
        覆盖写入时 **ttl 必须重给**：沿用旧值的做法会让「临时覆写成长期」变成
        静默失效，而这恰好是最容易出的错。
        """
        expires_at = _expires_at(ttl)
        entry = MemoryEntry(
            scope=scope,
            kind=kind,
            key=key,
            value=value,
            text=text,
            meta=dict(meta or {}),
            expires_at=expires_at,
        )
        stored = await self._call("put", entry, expected_version=expected_version)
        await self._sync_index(stored)
        return stored

    async def forget(self, scope: MemoryScope, kind: str, key: str) -> bool:
        """删除一条记忆及其语义索引。"""
        removed = await self._call("delete", scope, kind, key)
        if self._vectors is not None:
            self._vectors.delete([_vector_id(self._namespace, scope, kind, key)])
        return removed

    async def delete(self, scope: MemoryScope, kind: str, key: str) -> bool:
        """``forget`` 的别名，与 :meth:`MemoryStore.delete` 同名。

        两套名字并存是因为它们描述的层次不同：``forget`` 是记忆语义（用户让系统
        “忘掉这件事”），``delete`` 是存储语义（删一条记录）。但调用方不该为了记住
        “到底哪个叫哪个”去翻文档，所以两个都给，行为完全一致。
        """
        return await self.forget(scope, kind, key)

    # ------------------------------------------------------------------ 查询
    def get(self, scope: MemoryScope, kind: str, key: str) -> MemoryEntry | None:
        """取一条。已过期视为不存在（返回 ``None``）。

        存储是**异步实现**时请改用 ``await service.aget(...)``：同步方法里不能等待
        协程，这里 fail-fast 而不是把一个 coroutine 当值返回——否则调用方写
        ``if entry:`` 会恒为真，问题要到很后面才暴露。
        """
        entry = self._store.get(scope, kind, key)
        if inspect.isawaitable(entry):
            entry.close()  # 避免 "coroutine was never awaited" 警告
            raise MemoryError(
                "store 是异步实现，请改用 `await service.aget(...)`："
                "同步的 get() 无法在事件循环里等待它"
            )
        if entry is not None and entry.is_expired():
            return None
        return entry

    async def aget(self, scope: MemoryScope, kind: str, key: str) -> MemoryEntry | None:
        """``get`` 的异步版：同步 / 异步 store 都能用。"""
        entry = await self._call("get", scope, kind, key)
        if entry is not None and entry.is_expired():
            return None
        return entry

    def items(
        self,
        scope: MemoryScope,
        *,
        kind: str | None = None,
        limit: int = 100,
        prefix: str | None = None,
    ) -> Tuple[MemoryEntry, ...]:
        """列一批。已过期的不返回（因此结果可能少于 ``limit``）。

        异步 store 请用 ``await service.aitems(...)``。
        """
        listed = self._store.list(scope, kind=kind, limit=limit, prefix=prefix)
        if inspect.isawaitable(listed):
            listed.close()
            raise MemoryError("store 是异步实现，请改用 `await service.aitems(...)`")
        return tuple(entry for entry in listed if not entry.is_expired())

    def list(
        self,
        scope: MemoryScope,
        *,
        kind: str | None = None,
        limit: int = 100,
        prefix: str | None = None,
    ) -> Tuple[MemoryEntry, ...]:
        """``items`` 的别名，与 :meth:`MemoryStore.list` 同名。

        两套名字并存是因为语义层次不同：``items`` 强调「一堆记忆条目」，
        ``list`` 强调「列一批」这个动作。但调用方不该为了记住哪个叫哪个去翻
        文档，所以两个都给，行为完全一致。
        """
        return self.items(scope, kind=kind, limit=limit, prefix=prefix)

    async def aitems(
        self,
        scope: MemoryScope,
        *,
        kind: str | None = None,
        limit: int = 100,
        prefix: str | None = None,
    ) -> Tuple[MemoryEntry, ...]:
        """``items`` 的异步版：同步 / 异步 store 都能用。"""
        listed = await self._call("list", scope, kind=kind, limit=limit, prefix=prefix)
        return tuple(entry for entry in listed if not entry.is_expired())

    def digest(
        self,
        scope: MemoryScope | Sequence[MemoryScope],
        *,
        max_per_kind: int = 10,
    ) -> dict[str, list[MemoryEntry]]:
        """按 ``kind`` 分组并截断，供宿主拼 prompt 用。

        **只分组、不渲染文本**：模板（``"## 事实\\n- xxx"``）是宿主的文案风格，
        框架定不了也不该定。收上来的只有两件所有宿主都会重复写的逻辑：

        1. 按 ``kind`` 分组
        2. 每组截断到 ``max_per_kind`` 条——防止记忆淹没 prompt。各自实现的
           差异只会让行为难以预测，而每一家的默认值几乎都是“10 条”左右。

        给一组 scope 时按传入顺序合并：``user`` 层的偏好与 ``thread`` 层的上下文
        分层注入就靠这个。
        """
        if max_per_kind <= 0:
            raise MemoryError(f"max_per_kind 必须为正数，当前为 {max_per_kind!r}")
        grouped: dict[str, list[MemoryEntry]] = {}
        for one in _scope_list(scope):
            # 多取一批再截断：某类条目占比很高时，只取 max_per_kind 条会漏掉其它类
            for entry in self.items(one, limit=max_per_kind * 20):
                bucket = grouped.setdefault(entry.kind, [])
                if len(bucket) < max_per_kind:
                    bucket.append(entry)
        return grouped

    def purge_expired(self, scope: MemoryScope | Sequence[MemoryScope]) -> int:
        """物理删除已过期的记忆（连同语义索引）。返回删除条数。

        **不自动触发**：过期后``get`` 看不见、``recall`` 不返回，但记录仍在库里。
        删除是写操作，应该由宿主的定时任务显式调——一次读取顺带删数据，会让人
        在排查问题时对不上帐。

        ``MemoryStore`` 协议不提供全局枚举，所以必须告诉它清哪些 scope。
        """
        removed = 0
        for one in _scope_list(scope):
            # 多取一批：过期的可能夹在当中，只取 limit 条会漏
            listed = self._store.list(one, limit=1000)
            if inspect.isawaitable(listed):
                listed.close()
                raise MemoryError(
                    "store 是异步实现，请改用 `await service.apurge_expired(...)`"
                )
            for entry in listed:
                if not entry.is_expired():
                    continue
                deleted = self._store.delete(one, entry.kind, entry.key)
                if inspect.isawaitable(deleted):
                    deleted.close()
                    raise MemoryError(
                        "store 是异步实现，请改用 `await service.apurge_expired(...)`"
                    )
                if deleted:
                    removed += 1
                    if self._vectors is not None:
                        self._vectors.delete([entry.vector_id(self._namespace)])
        return removed

    async def apurge_expired(self, scope: MemoryScope | Sequence[MemoryScope]) -> int:
        """``purge_expired`` 的异步版：同步 / 异步 store 都能用。"""
        removed = 0
        for one in _scope_list(scope):
            for entry in await self._call("list", one, limit=1000):
                if not entry.is_expired():
                    continue
                if await self._call("delete", one, entry.kind, entry.key):
                    removed += 1
                    if self._vectors is not None:
                        self._vectors.delete([entry.vector_id(self._namespace)])
        return removed

    async def recall(
        self,
        query: str,
        scope: MemoryScope | Sequence[MemoryScope],
        *,
        kind: str | None = None,
        top_k: int = 5,
    ) -> Tuple[MemoryHit, ...]:
        """召回最相关的若干条。

        ``scope`` 可以是**单个 scope 或一组 scope**。给一组时按各 scope 分别召回、
        合并后统一按分数截断——跨层级回忆（先用 user 层的偏好，再用 thread 层的
        上下文）靠这个，而不是让调用方自己发两次请求再手工合并（合并的截断
        取舍很难写对，写错了表现为「明明有 6 条，只回来 5 条」）。

        没注入嵌入时退化为子串匹配（不报错）——「没有嵌入模型」是合法配置，
        本地小工具就常常不要语义。
        """
        if not query or not str(query).strip():
            raise MemoryError("recall 的 query 不能为空：空查询会召回任意条目，那不是检索")
        if top_k <= 0:
            raise MemoryError(f"top_k 必须为正数，当前为 {top_k!r}")

        scopes = _scope_list(scope)
        if len(scopes) == 1:
            return await self._recall_one(str(query).strip(), scopes[0], kind=kind, top_k=top_k)

        merged: list[MemoryHit] = []
        for one in scopes:
            merged.extend(
                await self._recall_one(str(query).strip(), one, kind=kind, top_k=top_k)
            )
        merged.sort(key=lambda hit: hit.score, reverse=True)
        return tuple(merged[:top_k])

    async def _recall_one(
        self,
        query: str,
        scope: MemoryScope,
        *,
        kind: str | None,
        top_k: int,
    ) -> Tuple[MemoryHit, ...]:
        if not self.semantic_enabled:
            return self._recall_substring(query, scope, kind=kind, top_k=top_k)

        assert self._embeddings is not None and self._vectors is not None
        vectors = await self._embeddings.aembed([query])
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
            if entry.is_expired():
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
            if entry.is_expired():
                continue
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


def _expires_at(ttl: float | int | timedelta | None) -> datetime | None:
    """把 ttl 换算成绝对过期时刻。``None`` 表示不过期。"""
    if ttl is None:
        return None
    if isinstance(ttl, timedelta):
        seconds = ttl.total_seconds()
    elif isinstance(ttl, bool):
        # bool 是 int 的子类，不拦的话 ttl=True 会静默变成 1 秒
        raise MemoryError("ttl 不能是布尔值")
    elif isinstance(ttl, (int, float)):
        seconds = float(ttl)
    else:
        raise MemoryError(
            f"ttl 必须是秒数、timedelta 或 None，当前为 {type(ttl).__name__}"
        )
    if seconds <= 0:
        raise MemoryError(f"ttl 必须为正数，当前为 {seconds}：否则条目一写入就过期")
    return datetime.now(timezone.utc) + timedelta(seconds=seconds)


def _scope_list(scope: MemoryScope | Sequence[MemoryScope]) -> Tuple[MemoryScope, ...]:
    """把单个 scope / 一组 scope 归一化成元组。"""
    if isinstance(scope, MemoryScope):
        return (scope,)
    scopes = tuple(scope)
    if not scopes:
        raise MemoryError("scope 不能为空序列：至少给一个分域主体")
    for one in scopes:
        if not isinstance(one, MemoryScope):
            raise MemoryError(f"scope 序列里有非法元素：{type(one).__name__}")
    return scopes
