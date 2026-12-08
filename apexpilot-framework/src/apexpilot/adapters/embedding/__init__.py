"""嵌入实现。宿主可换成任何满足 ``kernel.EmbeddingProvider`` 的实现。

三个内置的，按「要不要语义 / 手上是同步还是异步」选：

- :class:`HashingEmbedding` —— 零配置、确定性、**词面级**，用于链路验证与本地联调；
- :class:`OpenAICompatEmbedding` —— 真语义，需要 api_key，**同样零第三方依赖**；
- :class:`SyncEmbeddingAdapter` —— 把**宿主已有的同步嵌入实现**包装成 async 协议，
  不用改写业务代码（内部用 ``asyncio.to_thread``）。

用 ``is_semantic`` 属性区分前两者，上层可据此在 ``stats()`` 里如实告知使用者
「当前检索是不是语义检索」。
"""

from __future__ import annotations

from ...kernel.embedding import EmbeddingError
from .hashing import HashingEmbedding
from .openai_compat import OpenAICompatEmbedding
from .sync_adapter import SyncEmbeddingAdapter

# EmbeddingError 定义在 kernel（那是嵌入能力的宿主级协议），但使用者是从本模块
# 拿到实现的，构造出错时抛的就是它——这里不转发，宿主就得知道「去 kernel 里找
# 异常」这件无关实现的选择。
__all__ = (
    "EmbeddingError",
    "HashingEmbedding",
    "OpenAICompatEmbedding",
    "SyncEmbeddingAdapter",
)
