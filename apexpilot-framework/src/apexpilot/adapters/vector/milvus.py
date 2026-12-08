"""Milvus 向量库。

**定位与 Chroma 的区别**：

- :class:`ChromaVectorStore` —— 嵌入式，装完即用，适合**客户端/单机**；
- :class:`MilvusVectorStore` —— 需要独立的 Milvus 服务，适合**服务端/大库**。

Milvus 做不到「客户端默认」：完整版要起 etcd + minio（或 standalone 容器），
Lite 版不支持 Windows。所以它是「规模上去之后的选项」，不是开箱默认。

**度量必须是 COSINE**：宿主项目里 Milvus 用 ``IP``（内积），因为嵌入模型大多已
归一化、内积等价且更快。但本 SDK 的 ``VectorStore`` 协议约定「按余弦相似度降序」，
两种实现（Chroma / Memory / Milvus）给出同一查询的不同排序会让人无从排查，
所以这里显式用 COSINE。若你的向量已归一化，两者数值等价，不损失性能。

**meta 用 dynamic field**：协议里 ``meta`` 是任意 dict，而 Milvus 的 collection
需要预定义 schema。这里开 ``enable_dynamic_field``，meta 的键值自动存进
``$meta``，不需要为每个宿主定义字段——与 Chroma 的 schemaless 行为对齐。
"""

from __future__ import annotations

import threading
from typing import Any, Mapping, Sequence, Tuple

from ...kernel.vector import (
    DimensionMismatchError,
    VectorError,
    VectorHit,
    VectorRecord,
)

__all__ = ("MilvusVectorStore",)

_METRIC = "COSINE"
_MAX_ID_LEN = 512


def _require_pymilvus() -> Any:
    try:
        import pymilvus
    except ImportError as exc:  # pragma: no cover - 环境相关
        raise VectorError(
            "MilvusVectorStore 需要 pymilvus。两种装法都行：\n"
            "    pip install 'pymilvus>=2.4,<3'             # 直接用第三方包\n"
            "    pip install 'apexpilot-framework[milvus]'  # 同一件事，带版本约束"
        ) from exc
    return pymilvus


class MilvusVectorStore:
    """用 Milvus 实现的 ``VectorStore``。

    .. code-block:: python

        store = MilvusVectorStore(
            uri="http://localhost:19530",
            collection="apexpilot",
            dim=1024,
        )
        store.upsert([VectorRecord(id="d1#0", vector=(...), meta={"doc_id": "d1"})])

    :param uri: Milvus 服务地址，如 ``http://localhost:19530``；
        或本地文件路径（Lite 版）
    :param collection: 集合名
    :param dim: 向量维度。**Milvus 必须建集合时就知道维度**，所以这里必填
    :param token: 鉴权 token（Zilliz Cloud / 开了鉴权的自建实例）
    :param client: 直接注入 ``MilvusClient``（测试替身走这里）
    :param recreate_on_dim_change: 已有集合维度不符时是否重建。默认 ``False``：
        静默重建等于悄悄删光存量向量，必须调用方明确要求
    """

    __slots__ = ("_client", "_collection", "_dim", "_lock", "_owns_client", "_uri")

    def __init__(
        self,
        *,
        uri: str = "http://localhost:19530",
        collection: str = "default",
        dim: int,
        token: str = "",
        client: Any | None = None,
        recreate_on_dim_change: bool = False,
    ) -> None:
        if dim <= 0:
            raise ValueError(f"dim 必须为正数，当前 {dim!r}")
        if not collection or not collection.strip():
            raise ValueError("collection 不能为空")

        self._dim = int(dim)
        self._collection = collection.strip()
        self._lock = threading.Lock()

        if client is not None:
            self._client = client
            self._owns_client = False
            self._uri = None
        else:
            pymilvus = _require_pymilvus()
            kwargs: dict[str, Any] = {"uri": uri}
            if token:
                kwargs["token"] = token
            self._client = pymilvus.MilvusClient(**kwargs)
            self._owns_client = True
            self._uri = uri

        self._ensure_collection(recreate_on_dim_change=recreate_on_dim_change)

    # ------------------------------------------------------------------ 集合
    def _ensure_collection(self, *, recreate_on_dim_change: bool) -> None:
        pymilvus = _require_pymilvus()
        try:
            exists = self._client.has_collection(self._collection)
        except Exception as exc:  # noqa: BLE001
            raise VectorError(f"Milvus 连接/检查集合失败：{exc}") from exc

        if exists:
            existing_dim = self._read_dim()
            if existing_dim is not None and existing_dim != self._dim:
                if not recreate_on_dim_change:
                    raise DimensionMismatchError(existing_dim, self._dim)
                try:
                    self._client.drop_collection(self._collection)
                except Exception as exc:  # noqa: BLE001
                    raise VectorError(f"Milvus 重建集合失败：{exc}") from exc
                exists = False
            else:
                return

        schema = pymilvus.MilvusClient.create_schema(
            auto_id=False,
            # meta 键值自动落 $meta，不必为每个宿主预定义字段
            enable_dynamic_field=True,
        )
        schema.add_field(
            field_name="id", datatype=pymilvus.DataType.VARCHAR,
            is_primary=True, max_length=_MAX_ID_LEN,
        )
        schema.add_field(
            field_name="vector", datatype=pymilvus.DataType.FLOAT_VECTOR, dim=self._dim
        )
        index_params = self._client.prepare_index_params()
        index_params.add_index(
            field_name="vector", index_type="AUTOINDEX", metric_type=_METRIC
        )
        try:
            self._client.create_collection(
                collection_name=self._collection,
                schema=schema,
                index_params=index_params,
            )
        except Exception as exc:  # noqa: BLE001
            raise VectorError(f"Milvus 建集合失败：{exc}") from exc

    def _read_dim(self) -> int | None:
        """从已存在集合的 schema 里读出向量维度。读不到就返回 None。"""
        try:
            described = self._client.describe_collection(self._collection)
        except Exception:  # noqa: BLE001
            return None
        for field in described.get("fields", []):
            if field.get("name") == "vector":
                params = field.get("params") or {}
                value = params.get("dim")
                return int(value) if value is not None else None
        return None

    # ------------------------------------------------------------------ 查询
    @property
    def dim(self) -> int:
        return self._dim

    def count(self) -> int:
        try:
            rows = self._client.query(
                collection_name=self._collection,
                filter="",
                output_fields=["count(*)"],
            )
        except Exception as exc:  # noqa: BLE001
            raise VectorError(f"Milvus count 失败：{exc}") from exc
        if not rows:
            return 0
        for key, value in rows[0].items():
            if key.startswith("count"):
                return int(value)
        return 0

    def get(self, item_id: str) -> VectorRecord | None:
        rows = self._query_by_ids([item_id])
        return rows[0] if rows else None

    def get_many(self, ids: Sequence[str]) -> Tuple[VectorRecord, ...]:
        return tuple(self._query_by_ids(list(ids)))

    def _query_by_ids(self, ids: list[str]) -> list[VectorRecord]:
        if not ids:
            return []
        try:
            rows = self._client.query(
                collection_name=self._collection,
                filter=_ids_filter(ids),
                output_fields=["id", "vector", "*"],
            )
        except Exception as exc:  # noqa: BLE001
            raise VectorError(f"Milvus query 失败：{exc}") from exc
        return [_row_to_record(row) for row in rows]

    # ------------------------------------------------------------------ 写入
    def upsert(self, items: Sequence[VectorRecord]) -> int:
        if not items:
            return 0
        for item in items:
            self._check_dim(len(item.vector))
            if len(item.id) > _MAX_ID_LEN:
                raise VectorError(
                    f"id 超过 Milvus 主键上限 {_MAX_ID_LEN}：{item.id[:50]}..."
                )

        payload = [
            {"id": item.id, "vector": list(item.vector), **_scalar_meta(item.meta)}
            for item in items
        ]
        with self._lock:
            try:
                # Milvus 的 upsert 语义：主键存在则覆盖，不存在则插入
                self._client.upsert(collection_name=self._collection, data=payload)
            except Exception as exc:  # noqa: BLE001
                raise VectorError(f"Milvus upsert 失败（{len(items)} 条）：{exc}") from exc
        return len(items)

    def delete(self, ids: Sequence[str]) -> int:
        if not ids:
            return 0
        wanted = [str(item_id) for item_id in ids]
        with self._lock:
            try:
                existing = self._client.query(
                    collection_name=self._collection,
                    filter=_ids_filter(wanted),
                    output_fields=["id"],
                )
            except Exception as exc:  # noqa: BLE001
                raise VectorError(f"Milvus 删除前查询失败：{exc}") from exc
            found = [str(row.get("id")) for row in existing if row.get("id") is not None]
            if not found:
                return 0
            try:
                self._client.delete(
                    collection_name=self._collection, filter=_ids_filter(found)
                )
            except Exception as exc:  # noqa: BLE001
                raise VectorError(f"Milvus delete 失败：{exc}") from exc
        return len(found)

    def clear(self) -> None:
        """删除集合再重建。Milvus 不支持「无条件 delete」，删集合是唯一干净做法。"""
        with self._lock:
            try:
                self._client.drop_collection(self._collection)
            except Exception as exc:  # noqa: BLE001
                raise VectorError(f"Milvus clear 失败：{exc}") from exc
        self._ensure_collection(recreate_on_dim_change=False)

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

        kwargs: dict[str, Any] = {
            "collection_name": self._collection,
            "data": [list(vector)],
            "anns_field": "vector",
            "limit": int(top_k),
            "output_fields": ["*"],
            "search_params": {"metric_type": _METRIC, "params": {}},
        }
        if where:
            kwargs["filter"] = _to_milvus_filter(where)

        try:
            raw = self._client.search(**kwargs)
        except Exception as exc:  # noqa: BLE001
            raise VectorError(f"Milvus search 失败：{exc}") from exc

        rows = raw[0] if raw else []
        hits = [
            VectorHit(
                id=str(row.get("id") or (row.get("entity") or {}).get("id")),
                # COSINE 在 Milvus 里返回的就是相似度（越大越相近），无需换算
                score=float(row.get("distance", 0.0)),
                meta=_record_meta(row),
            )
            for row in rows
        ]
        hits.sort(key=lambda hit: (-hit.score, hit.id))
        return tuple(hits[:top_k])

    # ------------------------------------------------------------------ 内部
    def _check_dim(self, actual: int) -> None:
        if actual <= 0:
            raise DimensionMismatchError(self._dim, actual)
        if actual != self._dim:
            raise DimensionMismatchError(self._dim, actual)

    def __repr__(self) -> str:
        where = self._uri if self._uri is not None else "injected-client"
        return f"MilvusVectorStore(uri={where}, collection={self._collection!r}, dim={self._dim})"


def _ids_filter(ids: Sequence[str]) -> str:
    """``id in ["a", "b"]``；id 里含引号时转义，避免拼出非法表达式。"""
    quoted = ", ".join('"' + str(item_id).replace('"', '\\"') + '"' for item_id in ids)
    return f"id in [{quoted}]"


def _to_milvus_filter(where: Mapping[str, Any]) -> str:
    """把协议的等值过滤转成 Milvus 表达式：``{"doc_id": "x"}`` → ``doc_id == "x"``。"""
    parts: list[str] = []
    for key, value in where.items():
        if isinstance(value, str):
            escaped = value.replace('"', '\\"')
            parts.append(f'{key} == "{escaped}"')
        elif isinstance(value, bool):
            parts.append(f"{key} == {str(value).lower()}")
        elif isinstance(value, (int, float)):
            parts.append(f"{key} == {value}")
        else:
            raise VectorError(
                f"Milvus 过滤只支持 str/int/float/bool，{key!r} 收到 {type(value).__name__}"
            )
    return " and ".join(parts)


def _scalar_meta(meta: Mapping[str, Any]) -> dict[str, Any]:
    """dynamic field 只收标量；复杂类型转 JSON 字符串（与 Chroma 适配器同口径）。"""
    out: dict[str, Any] = {}
    for key, value in meta.items():
        if value is None:
            continue
        if isinstance(value, (str, int, float, bool)):
            out[str(key)] = value
        else:
            import json

            out[str(key)] = json.dumps(value, ensure_ascii=False, default=str)
    return out


def _record_meta(row: Mapping[str, Any]) -> dict[str, Any]:
    """从 search / query 结果里取回 meta。

    **两种形状都要处理**（真实集成测试踩出来的）：

    - ``query`` 返回**扁平**行：``{"id": ..., "vector": ..., "doc_id": "d1"}``
    - ``search`` 返回**嵌套**行：``{"id": ..., "distance": 0.9, "entity": {...}}``
      —— dynamic field 在 ``entity`` 里面。不摊平就会得到
      ``meta={"entity": {"id": ..., "vector": [...]}}`` 这种把整行塞进去的错误结果。
    """
    reserved = {"id", "vector", "distance", "$meta", "pk", "entity"}
    entity = row.get("entity")
    source: Mapping[str, Any] = entity if isinstance(entity, Mapping) else row

    meta: dict[str, Any] = {}
    nested = source.get("$meta") or row.get("$meta")
    if isinstance(nested, Mapping):
        meta.update({str(k): v for k, v in nested.items()})
    for key, value in source.items():
        if key in reserved or key in meta:
            continue
        meta[str(key)] = value
    return meta


def _row_to_record(row: Mapping[str, Any]) -> VectorRecord:
    item_id = str(row.get("id"))
    vector = row.get("vector")
    if vector is None:
        raise VectorError(f"Milvus 返回的行缺少 vector（id={item_id!r}）")
    return VectorRecord(
        id=item_id,
        vector=tuple(float(value) for value in vector),
        meta=_record_meta(row),
    )
