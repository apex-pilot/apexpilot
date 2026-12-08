"""把任意「文本 → 向量」函数包成 ``EmbeddingProvider``。

这是接入自定义嵌入的**最低成本方式**：不用写类、不用记三个成员方法，
给一个函数就行。

典型场景：

- 宿主的嵌入服务不走标准 OpenAI 形状（自研接口、特殊认证、模板化调用）；
- 临时接一个实现进来做链路验证；
- 在测试里替换掉真实调用。

与另外两个内置实现的定位差异：

- :class:`HashingEmbedding` —— 完全不用外部服务，用于跑通链路；
- :class:`OpenAICompatEmbedding` —— 服务是标准形状时首选；
- :class:`SyncEmbeddingAdapter` —— 宿主**已经有一个类**、只是它是同步的；
- :class:`CallableEmbedding` —— 宿主**只有一个函数**，或者形状完全自定义。
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Callable, Sequence

from ...kernel.embedding import EmbeddingError

__all__ = ("CallableEmbedding",)


class CallableEmbedding:
    """用宿主提供的函数实现 ``EmbeddingProvider``。

    .. code-block:: python

        def my_embed(texts: list[str]) -> list[list[float]]:
            # 调你自己的服务；同步阻塞也没关系，框架会丢到线程池
            return [[0.1, 0.2, 0.3] for _ in texts]

        emb = CallableEmbedding(my_embed, dim=3, model_id="my-service-v1")

    也可以传 async 函数，签名相同：``async def my_embed(texts) -> ...``。

    **框架会校验三件事**（协议要求，错了必须立刻报错而不是让脏数据入库）：

    1. 返回条数与入参**严格一致**——少一条就会让「第 i 个 chunk 配第 i 个向量」
       这个约定失效，错位在检索时表现为「搜到了别的段落」，极难查；
    2. 每条向量维度与 ``dim`` 一致——维度变了必须换新的 ``model_id``，
       否则存量向量全部作废却没有任何信号；
    3. 返回值非空时不能是空向量。

    :param func: 同步或异步函数，签名 ``(texts: Sequence[str]) -> Sequence[Sequence[float]]``
    :param dim: 向量维度，必须与实际返回一致
    :param model_id: 模型标识（供应商 + 模型名 + 版本），用于排查「换了模型没重入库」
    """

    __slots__ = ("_func", "_dim", "_model_id", "_is_async")

    def __init__(
        self,
        func: Callable[[Sequence[str]], Any],
        *,
        dim: int,
        model_id: str,
    ) -> None:
        if not callable(func):
            raise EmbeddingError("CallableEmbedding 需要可调用的 func")
        if dim <= 0:
            raise EmbeddingError(f"dim 必须为正数，当前 {dim!r}")
        if not model_id or not model_id.strip():
            raise EmbeddingError(
                "model_id 不能为空：排查「换了模型没重入库」全靠它"
            )
        self._func = func
        self._dim = int(dim)
        self._model_id = model_id.strip()
        self._is_async = inspect.iscoroutinefunction(func)

    @property
    def dim(self) -> int:
        return self._dim

    @property
    def model_id(self) -> str:
        return self._model_id

    def _validate(self, vectors: Any, expected: int) -> tuple[tuple[float, ...], ...]:
        if vectors is None:
            raise EmbeddingError("嵌入函数返回了 None")
        try:
            items = list(vectors)
        except TypeError as exc:
            raise EmbeddingError(
                f"嵌入函数必须返回可迭代的向量序列，实际为 {type(vectors).__name__}"
            ) from exc

        if len(items) != expected:
            raise EmbeddingError(
                f"嵌入条数与输入不一致：入参 {expected} 条，返回 {len(items)} 条。"
                "这会让「第 i 个 chunk 配第 i 个向量」的约定失效"
            )

        out: list[tuple[float, ...]] = []
        for index, item in enumerate(items):
            try:
                vector = tuple(float(value) for value in item)
            except (TypeError, ValueError) as exc:
                raise EmbeddingError(
                    f"第 {index} 条向量无法转成数值序列：{exc}"
                ) from exc
            if not vector:
                raise EmbeddingError(f"第 {index} 条向量为空")
            if len(vector) != self._dim:
                raise EmbeddingError(
                    f"第 {index} 条向量维度为 {len(vector)}，与声明的 dim={self._dim} 不符"
                )
            out.append(vector)
        return tuple(out)

    async def aembed(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        batch = [str(text) for text in texts]
        if not batch:
            return ()

        try:
            if self._is_async:
                raw = await self._func(batch)
            else:
                # 同步函数可能阻塞（网络请求），丢线程池避免卡住事件循环
                raw = await asyncio.to_thread(self._func, batch)
        except EmbeddingError:
            raise
        except Exception as exc:  # noqa: BLE001 - 统一成协议异常，调用方只需 catch 一个
            raise EmbeddingError(
                f"嵌入函数执行失败：{type(exc).__name__}: {exc}"
            ) from exc

        return self._validate(raw, len(batch))
