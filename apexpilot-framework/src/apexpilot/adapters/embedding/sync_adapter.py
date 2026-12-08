"""把同步嵌入实现包装成 ``EmbeddingProvider``（async ``aembed``）。

**什么时候用**：宿主已有的嵌入实现多半是同步的——一个 ``requests.post`` 包一层
就够了（ApexPilot server 的 ``OpenAICompatibleEmbedding`` 正是如此）。把它改成
async 要动业务代码、牵连所有调用点；而 ``to_thread`` 只需一行包装。

**为什么用 ``asyncio.to_thread`` 而不是 ``loop.run_in_executor``**：前者自动取默认
线程池、自动传播 ``contextvars``，不需要每次自己拿到 loop 和 executor。后者在
「事件循环不是当前线程的」场景下很容易写错，而那种错误往往要到线上偶发超时才
暴露。

**代价**：每次调用多一次线程调度（微秒级）。真正的开销在嵌入模型自己的网络往返
上，所以对**批量入库**可忽略；但**不要**用它做逐条高频调用（比如每条消息都
``aembed([one])``）——那种场景应该让宿主直接实现 async，否则线程池会变成瓶颈。
"""

from __future__ import annotations

import asyncio
from typing import Any, Sequence

from ...kernel.embedding import EmbeddingError

__all__ = ("SyncEmbeddingAdapter",)


class SyncEmbeddingAdapter:
    """把同步嵌入实现适配成 ``EmbeddingProvider``。

    被包装对象只需满足以下之一（按优先级）：

    - ``embed_documents(texts) -> list[list[float]]``（推荐，一次批量）
    - ``embed(texts) -> list[list[float]]``
    - ``embed_query(text) -> list[float]``（只能单条，批量时逐条调用，慢）

    ``dim`` / ``model_id`` 从内层同名属性读取，并兼容 ``dimensions`` /
    ``model_name`` 这两种常见别名——ApexPilot server 的实现用的就是后者。
    """

    __slots__ = ("_batch_fn", "_inner")

    def __init__(self, inner: Any) -> None:
        if inner is None:
            raise EmbeddingError("SyncEmbeddingAdapter 需要一个同步嵌入实现，当前为 None")
        self._inner = inner
        self._batch_fn = self._pick_batch_fn(inner)

    @staticmethod
    def _pick_batch_fn(inner: Any) -> Any:
        for name in ("embed_documents", "embed"):
            fn = getattr(inner, name, None)
            if callable(fn):
                return fn
        single = getattr(inner, "embed_query", None)
        if callable(single):
            # None 是标记：只能逐条。用单独属性而不是哨兵值，避免和"方法本身是 None"混淆
            return None
        raise EmbeddingError(
            f"{type(inner).__name__} 没有 embed_documents / embed / embed_query，"
            "无法适配：至少提供一个能批量或单条嵌入的方法"
        )

    # ---------------------------------------------------------------- 契约属性
    @property
    def dim(self) -> int:
        value = getattr(self._inner, "dim", None)
        if value is None:
            value = getattr(self._inner, "dimensions", None)
        if value is None:
            raise EmbeddingError(
                f"{type(self._inner).__name__} 没有 dim（或 dimensions）属性："
                "EmbeddingProvider 契约要求能报告向量维度，"
                "否则上层无法判断「换了模型要不要重建索引」"
            )
        return int(value)

    @property
    def model_id(self) -> str:
        value = getattr(self._inner, "model_id", None)
        if value is None:
            value = getattr(self._inner, "model_name", None)
        if value is None:
            # 退化成一个稳定标识而不是抛错：老实现常常只有 model_name 甚至都没有，
            # 为一个"排查用"的字段硬性拦截接入，代价大于收益。
            cls = type(self._inner)
            return f"{cls.__module__}.{cls.__name__}"
        return str(value)

    @property
    def is_semantic(self) -> bool:
        """转发内层的 ``is_semantic``；缺失时按 ``True``（同步实现通常是真语义）。"""
        return bool(getattr(self._inner, "is_semantic", True))

    # ---------------------------------------------------------------- 嵌入
    async def aembed(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        """批量嵌入。空输入返回空元组（与 ``EmbeddingProvider`` 契约一致）。"""
        if not texts:
            return ()
        payload = [str(t) for t in texts]
        raw = await asyncio.to_thread(self._embed_sync, payload)
        return self._normalize(raw, expected=len(payload))

    def _embed_sync(self, texts: list[str]) -> Any:
        if self._batch_fn is not None:
            return self._batch_fn(texts)
        single = getattr(self._inner, "embed_query")
        return [single(t) for t in texts]

    @staticmethod
    def _normalize(raw: Any, *, expected: int) -> tuple[tuple[float, ...], ...]:
        if raw is None:
            raise EmbeddingError("嵌入实现返回了 None：应返回与输入等长的向量序列")
        vectors = tuple(tuple(float(x) for x in vec) for vec in raw)
        if len(vectors) != expected:
            # 这条校验值得单独写死：少一条就会让「第 i 个 chunk 对应第 i 个向量」
            # 这个约定失效，错位在检索时表现为「搜到了别的段落」，极难查。
            raise EmbeddingError(
                f"嵌入条数不匹配：输入 {expected} 条，返回 {len(vectors)} 条。"
                "条数必须严格一致，否则 chunk 与向量会错位"
            )
        return vectors
