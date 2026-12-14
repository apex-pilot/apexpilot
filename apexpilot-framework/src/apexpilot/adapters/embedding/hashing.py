"""确定性哈希嵌入：只用标准库、可重复、**不是语义模型**。

它把文本的字符 n-gram 与词项哈希到固定维度。相似文本（共享 n-gram 多）会得到
较高的余弦相似度，所以「切分 → 入库 → 检索 → 重排」整条链路能在没有任何外部
服务的情况下真跑起来。

**它没有同义词语义**：`"模型网关"` 与 `"model gateway"` 在它眼里毫不相干。所以：

- 用途：单元测试、demo、本地联调试通链路；
- 真实场景请换 OpenAI / bge / 本地 embedding 服务——它们才实现
  :class:`~apexpilot.kernel.embedding.EmbeddingProvider` 要的那个语义质量。

之所以还要在 SDK 里带一个，是因为「不装任何第三方库也能跑通」是这层的验收标准（架构 §2
的 Embedded 形态）。少了它，每个集成方都要先配一个嵌服务才能看到第一条检索结果。

哈希用 ``zlib.crc32`` 而不是内置 ``hash()``：后者对 str 有随机化种子
（``PYTHONHASHSEED``），同一进程内稳定、跨进程不稳定——入库与检索一旦在不同进程，
向量就对不上了。
"""

from __future__ import annotations

import math
import re
import zlib
from typing import Sequence, Tuple

__all__ = ("HashingEmbedding",)

_WORD = re.compile(r"[a-z0-9_]{2,}")
_SPACE = re.compile(r"\s+")


class HashingEmbedding:
    """把文本哈希成 L2 归一化的定长向量。

    ``dim`` 越大碰撞越少、相关性区分度越好，代价是内存与暴力检索耗时线性上升。
    256 维对「几百到几千个 chunk」的 demo 足够。
    """

    __slots__ = ("_dim", "_ngram")

    #: 明确标注：本实现**没有同义词语义**。「模型网关」与「model gateway」在它眼里
    #: 毫不相干。上层据此在 ``stats()`` 里如实告知「当前是词面检索」，
    #: 而不是让人误以为检索已经语义化。
    is_semantic = False

    def __init__(self, *, dim: int = 256, ngram: int = 2) -> None:
        if dim <= 0:
            raise ValueError(f"dim 必须为正数，当前为 {dim!r}")
        if ngram < 1:
            raise ValueError(f"ngram 必须为正数，当前为 {ngram!r}")
        self._dim = dim
        self._ngram = ngram

    @property
    def dim(self) -> int:
        return self._dim

    @property
    def model_id(self) -> str:
        # 带上维度与 ngram：参数一变，model_id 就变，存量索引该重建这件事才看得见
        return f"hashing-v1-dim{self._dim}-n{self._ngram}"

    async def aembed(self, texts: Sequence[str]) -> Tuple[Tuple[float, ...], ...]:
        return self.embed(texts)

    def embed(self, texts: Sequence[str]) -> Tuple[Tuple[float, ...], ...]:
        """同步批量嵌入。

        纯 CPU、无 IO，所以同步版是**原生**的（``aembed`` 反过来委托它），
        而不是「异步实现再包线程」。宿主在同步上下文里（批量入库前的预处理、
        CLI 工具）可以直接用，也满足
        :class:`~apexpilot.adapters.embedding.sync_adapter.SyncEmbeddingAdapter`
        对「批量同步方法」的要求。
        """
        return tuple(self.embed_one(str(text)) for text in texts)

    def embed_one(self, text: str) -> Tuple[float, ...]:
        """单条嵌入（公开版 ``_embed_one``：确定性纯函数，同步调用方需要它）。"""
        return self._embed_one(text)

    # ------------------------------------------------------------------ 内部
    def _embed_one(self, text: str) -> Tuple[float, ...]:
        vector = [0.0] * self._dim
        for token in self._tokens(text):
            vector[zlib.crc32(token.encode("utf-8")) % self._dim] += 1.0
        norm = math.sqrt(sum(value * value for value in vector))
        if norm <= 0.0:
            return tuple(vector)
        return tuple(value / norm for value in vector)

    def _tokens(self, text: str) -> list[str]:
        lowered = text.lower()
        tokens = _WORD.findall(lowered)
        # 去掉空白后按字符 n-gram 切：中文没有词边界，n-gram 是只用标准库时最实用的近似
        compact = _SPACE.sub("", lowered)
        for index in range(len(compact) - self._ngram + 1):
            tokens.append(compact[index : index + self._ngram])
        return tokens

    def __repr__(self) -> str:
        return f"HashingEmbedding(dim={self._dim}, ngram={self._ngram})"
