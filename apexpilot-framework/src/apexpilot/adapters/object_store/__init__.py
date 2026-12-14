"""对象 / 文件存储实现。

- :class:`LocalFileStore` —— 把本地目录当作 ``ObjectStore`` 用，**只用标准库**；
  宿主在测试、单机部署、或还没接对象存储时用它兜底。

**云存储实现（S3 / COS / MinIO）SDK 侧不提供**。定位是「快速实现智能体产品开发」，
对象存储属于部署基础设施：endpoint、凭据、桶策略、CDN、私有桶的签名策略都是
**产品决策**，收进框架只会让核心包变重，还绑定了某家的行为细节。

协议在 ``kernel.storage.ObjectStore``（put / get / delete / exists / presign /
list_prefix），宿主用 boto3 包一层即可，几十行的事。
"""

from __future__ import annotations

from .local import LocalFileStore

__all__ = ("LocalFileStore",)
