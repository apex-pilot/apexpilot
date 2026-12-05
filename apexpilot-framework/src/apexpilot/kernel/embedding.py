"""嵌入模型适配接口（SPI）。

文本 → 向量。**不放进 ``agentkit/model`` 的 ``ModelProvider``**，原因是它们虽然
常来自同一厂商，却是不同的端点、不同的模型，而且有大量只做其中一件的实现：

- 本地 embedding 服务（只做 embed）；
- 专做 rerank 的小模型（只做打分）；
- 多数聊天模型提供方同时提供 embed，但那是两个 API。

合成一个协议，等于强迫「只做 chat 的 provider」实现一个它没法实现的方法，最后
必然退化成 `raise NotImplementedError`——那比分成两个协议糟糕得多。

依赖纪律同 kernel：本模块不 import 任何第三方库，只定义形状。
"""

from __future__ import annotations

from typing import Protocol, Sequence, runtime_checkable

__all__ = ("EmbeddingError", "EmbeddingProvider")


class EmbeddingError(Exception):
    """嵌入失败。``str(exc)`` 形如 ``embedding: 说明``。"""

    code = "embedding"

    def __init__(self, message: str) -> None:
        super().__init__(f"{self.code}: {message}")


@runtime_checkable
class EmbeddingProvider(Protocol):
    """把一批文本映射成向量。

    实现方需保证：

    - ``aembed`` 返回的条数与入参**严格一致**（少一条就会让「第 i 个 chunk 对应
      第 i 个向量」这个约定失效，错位在检索时表现为「搜到了别的段落」，极难查）；
    - 同一文本重复调用返回**同一向量**（确定性）。带随机性会让重复入库产生不同
      结果，且无法复现问题；
    - ``dim`` 与实际返回的维度一致。维度变了必须换新的 ``model_id``，否则存量
      向量全部作废而没有任何信号。

    ``aembed`` 是 async 的：它多半要走网络。与之相对，``VectorStore`` 是同步的
    ——它做的是本地内存或数据库操作。这个不对称是刻意的。
    """

    @property
    def dim(self) -> int:
        """向量维度。"""

    @property
    def model_id(self) -> str:
        """嵌入模型标识（供应商 + 模型名 + 版本），用于排查「换了模型没重入库」。"""

    async def aembed(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        """批量嵌入。空输入返回空元组。"""
