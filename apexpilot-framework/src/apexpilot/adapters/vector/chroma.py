"""ChromaDB 持久化向量库。

**为什么用 Chroma**：它是少数「装完就能用、不需要额外起服务」的向量库——
``PersistentClient(path=...)`` 直接把数据写成本地 sqlite + 二进制索引，
适合单机部署与嵌入式形态，以及不想为了几百条向量就起一个向量数据库服务的场景。

**它不负责算向量**：Chroma 只存和检索，向量是 embedding 模型（bge-m3 / OpenAI /
本地 ollama）算好再交给它的。所以**向量库和嵌入模型必须配套部署**——只把 Chroma 搬到
另一台机器而模型留在原处，那台机器上的库就永远是空的。

**为什么不在核心包**：``chromadb`` 会带进来 onnxruntime / numpy 等重依赖（几百 MB），
而本 SDK 的 ``dependencies = []`` 是硬约束——嵌入式形态必须轻。所以：

- 依赖走 extras 或直接装第三方包，两种都行（extras 只是附带版本约束）：
  ``pip install 'chromadb>=0.5,<2'`` 或 ``pip install 'apexpilot-framework[chroma]'``
- 本模块**顶层不 import chromadb**，构造时才探；没装的人 import apexpilot 不受影响

**多进程并发**：Chroma 的 ``PersistentClient`` 底层是 sqlite，**写操作不是多进程安全的**。
同一目录被两个进程同时写会出现锁等待甚至损坏索引。同一台机器上多个进程（服务 +
CLI 工具 + 多个实例）同时写时要当心。这一点不会在 API 层面拦住你（拦不住，
而且很多人是单进程），但必须知道。
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Mapping, Sequence, Tuple

from ...kernel.vector import (
    DimensionMismatchError,
    VectorError,
    VectorHit,
    VectorRecord,
)

__all__ = ("ChromaVectorStore",)


def _require_chromadb() -> Any:
    """延迟导入；没装时给可执行的提示，而不是一句 ModuleNotFoundError。"""
    try:
        import chromadb
    except ImportError as exc:  # pragma: no cover - 环境相关
        raise VectorError(
            "ChromaVectorStore 需要 chromadb。两种装法都行：\n"
            "    pip install 'chromadb>=0.5,<2'              # 直接用第三方包\n"
            "    pip install 'apexpilot-framework[chroma]'   # 同一件事，带版本约束"
        ) from exc
    return chromadb


class ChromaVectorStore:
    """用 Chroma 实现的 ``VectorStore``。

    .. code-block:: python

        store = ChromaVectorStore(path="~/.apexpilot/vectors/chroma")
        store.upsert([VectorRecord(id="d1#0", vector=(0.1, 0.2, 0.3))])
        hits = store.search([0.1, 0.2, 0.3], top_k=5)

    距离度量固定为 **cosine**，与 ``MemoryVectorStore`` 的口径一致：协议约定
    「按余弦相似度降序」，如果这里用默认的 l2，同一个查询在两种实现下会给出
    不同排序，测试和线上就会对不上。

    :param path: 持久化目录。传 ``None`` 且不传 ``client`` 时用进程内临时库
        （测试用，进程退出即丢）。
    :param collection: 集合名。一个目录里可以有多个集合，互不干扰。
    :param client: 直接注入已构造的 Chroma client（EphemeralClient / HttpClient /
        测试替身都走这里）。传了它就忽略 ``path``。
    :param dim: 期望维度。给了就在写入/查询前校验，把「换了模型忘了重建索引」
        变成立即失败；不给则依赖 Chroma 自身报错。
    """

    __slots__ = ("_client", "_collection", "_dim", "_lock", "_owns_client", "_path")

    def __init__(
        self,
        *,
        path: str | Path | None = None,
        collection: str = "default",
        client: Any | None = None,
        dim: int | None = None,
    ) -> None:
        if dim is not None and dim <= 0:
            raise ValueError(f"dim 必须为正数，当前 {dim!r}")
        if not collection or not collection.strip():
            raise ValueError("collection 不能为空")

        if client is not None:
            self._client = client
            self._owns_client = False
            self._path = None
        else:
            chromadb = _require_chromadb()
            if path is None:
                self._client = chromadb.EphemeralClient()
                self._path = None
            else:
                # expanduser 让 "~/.apexpilot/..." 能直接用；mkdir 是有意的：
                # Chroma 会自己建目录，但父目录不存在时报错信息很难懂
                resolved = Path(path).expanduser()
                resolved.mkdir(parents=True, exist_ok=True)
                self._client = chromadb.PersistentClient(path=str(resolved))
                self._path = resolved
            self._owns_client = True

        try:
            self._collection = self._client.get_or_create_collection(
                name=collection,
                # cosine 必须显式声明：默认是 l2，换度量等于换了检索语义，
                # 而且已建的集合再改这个参数不生效（需要重建）
                metadata={"hnsw:space": "cosine"},
            )
        except Exception as exc:  # noqa: BLE001 - 统一成协议异常
            raise VectorError(f"打开 Chroma 集合 {collection!r} 失败：{exc}") from exc

        self._dim = dim
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ 查询
    @property
    def dim(self) -> int | None:
        return self._dim

    @property
    def path(self) -> Path | None:
        """持久化目录；进程内库为 ``None``。"""
        return self._path

    def count(self) -> int:
        try:
            return int(self._collection.count())
        except Exception as exc:  # noqa: BLE001
            raise VectorError(f"Chroma count 失败：{exc}") from exc

    def get(self, item_id: str) -> VectorRecord | None:
        items = self.get_many([item_id])
        return items[0] if items else None

    def get_many(self, ids: Sequence[str]) -> Tuple[VectorRecord, ...]:
        if not ids:
            return ()
        try:
            raw = self._collection.get(
                ids=list(ids), include=["embeddings", "metadatas"]
            )
        except Exception as exc:  # noqa: BLE001
            raise VectorError(f"Chroma get 失败：{exc}") from exc

        got_ids = raw.get("ids") or []
        embeddings = raw.get("embeddings")
        metadatas = raw.get("metadatas") or []
        if embeddings is None:
            return ()

        records: list[VectorRecord] = []
        for index, item_id in enumerate(got_ids):
            vector = embeddings[index]
            if vector is None:
                continue
            meta = metadatas[index] if index < len(metadatas) else None
            records.append(
                VectorRecord(
                    id=str(item_id),
                    vector=tuple(float(value) for value in vector),
                    meta=dict(meta or {}),
                )
            )
        return tuple(records)

    # ------------------------------------------------------------------ 写入
    def upsert(self, items: Sequence[VectorRecord]) -> int:
        if not items:
            return 0
        for item in items:
            self._check_dim(len(item.vector))

        ids = [item.id for item in items]
        embeddings = [list(item.vector) for item in items]
        # Chroma 明确拒绝空 dict（"Expected metadata to be a non-empty dict"），
        # 所以无 meta 时必须传 None 而不是 {}——这是踩过的坑
        metadatas = [_clean_meta(item.meta) or None for item in items]

        with self._lock:
            try:
                self._collection.upsert(
                    ids=ids, embeddings=embeddings, metadatas=metadatas
                )
            except Exception as exc:  # noqa: BLE001
                raise VectorError(f"Chroma upsert 失败（{len(items)} 条）：{exc}") from exc
            if self._dim is None:
                self._dim = len(items[0].vector)
        return len(items)

    def delete(self, ids: Sequence[str]) -> int:
        """按 id 删除，返回**实际删除条数**（不存在的 id 不算）。

        Chroma 的 ``delete`` 对不存在的 id 不报错也不告诉你删了几条，所以先查再删。
        """
        if not ids:
            return 0
        wanted = list(ids)
        with self._lock:
            try:
                existing = self._collection.get(ids=wanted, include=[])
            except Exception as exc:  # noqa: BLE001
                raise VectorError(f"Chroma 删除前查询失败：{exc}") from exc
            found = [str(item_id) for item_id in (existing.get("ids") or [])]
            if not found:
                return 0
            try:
                self._collection.delete(ids=found)
            except Exception as exc:  # noqa: BLE001
                raise VectorError(f"Chroma delete 失败：{exc}") from exc
        return len(found)

    def clear(self) -> None:
        """清空集合内容。

        不用 ``delete(where={})``——Chroma 要求 where 恰好有一个操作符，空 dict 直接报
        ``Expected where to have exactly one operator``。也不重建集合：重建会丢
        ``hnsw:space`` 元数据，一旦中途失败连集合都没了。先取全量 id 再删最稳。

        注意：这一操作把整个集合的 id 读进内存。存几十万条时应该建新集合再切流，
        而不是调这个。
        """
        with self._lock:
            try:
                existing = self._collection.get(include=[])
                ids = [str(item_id) for item_id in (existing.get("ids") or [])]
                if not ids:
                    return
                self._collection.delete(ids=ids)
            except Exception as exc:  # noqa: BLE001
                raise VectorError(f"Chroma clear 失败：{exc}") from exc

    # ------------------------------------------------------------------ 检索
    def search(
        self,
        vector: Sequence[float],
        *,
        top_k: int = 5,
        where: Mapping[str, Any] | None = None,
    ) -> Tuple[VectorHit, ...]:
        if top_k <= 0:
            raise ValueError(f"top_k 必须为正数，当前 {top_k!r}")
        self._check_dim(len(vector))

        query_kwargs: dict[str, Any] = {
            "query_embeddings": [list(vector)],
            "n_results": int(top_k),
            "include": ["metadatas", "distances"],
        }
        if where:
            query_kwargs["where"] = _to_chroma_where(where)

        try:
            raw = self._collection.query(**query_kwargs)
        except Exception as exc:  # noqa: BLE001
            raise VectorError(f"Chroma query 失败：{exc}") from exc

        ids = (raw.get("ids") or [[]])[0] or []
        distances = (raw.get("distances") or [[]])[0] or []
        metadatas = (raw.get("metadatas") or [[]])[0] or []

        hits: list[VectorHit] = []
        for index, item_id in enumerate(ids):
            distance = float(distances[index]) if index < len(distances) else 1.0
            meta = metadatas[index] if index < len(metadatas) else None
            hits.append(
                VectorHit(
                    id=str(item_id),
                    # cosine 空间里 distance = 1 - similarity，转回相似度才能满足
                    # 「分数越大越相关」的协议约定
                    score=1.0 - distance,
                    meta=dict(meta or {}),
                )
            )
        # 分数相同按 id 升序：结果必须确定，否则同样查询两次可能不同
        hits.sort(key=lambda hit: (-hit.score, hit.id))
        return tuple(hits)

    # ------------------------------------------------------------------ 内部
    def _check_dim(self, actual: int) -> None:
        if actual <= 0:
            raise DimensionMismatchError(self._dim or 0, actual)
        if self._dim is not None and actual != self._dim:
            raise DimensionMismatchError(self._dim, actual)

    def __repr__(self) -> str:
        location = self._path if self._path is not None else "in-memory"
        return f"ChromaVectorStore(path={location!s}, count={self.count()})"


def _clean_meta(meta: Mapping[str, Any]) -> dict[str, Any]:
    """Chroma 的 metadata 只接受 str/int/float/bool，**且不接受空 dict**。

    宿主 meta 里常有 list / dict / None（比如 tags、嵌套配置）。直接塞进去会整批
    upsert 失败，且错误信息指向 Chroma 内部、看不出是哪条数据的问题——所以在
    这里就地降级：None 丢掉，其他复杂类型转 JSON 字符串。

    注意：全被丢掉后返回空 dict，调用方需要把它转成 ``None`` 再交给 Chroma。
    """
    cleaned: dict[str, Any] = {}
    for key, value in meta.items():
        if value is None:
            continue
        if isinstance(value, (str, int, float, bool)):
            cleaned[str(key)] = value
        else:
            import json

            cleaned[str(key)] = json.dumps(value, ensure_ascii=False, default=str)
    return cleaned


def _to_chroma_where(where: Mapping[str, Any]) -> dict[str, Any]:
    """把协议里的等值过滤转成 Chroma 的 where 语法。

    协议约定 ``where`` 只做等值：``{"doc_id": "x"}``。Chroma 的写法是
    ``{"doc_id": {"$eq": "x"}}``；多个条件之间是 **and** 关系（协议没定义 or，
    这里也不臆造）。
    """
    if len(where) == 1:
        key, value = next(iter(where.items()))
        return {key: {"$eq": value}}
    return {"$and": [{key: {"$eq": value}} for key, value in where.items()]}
