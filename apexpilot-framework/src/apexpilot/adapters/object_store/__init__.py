"""对象 / 文件存储实现。

- :class:`LocalFileStore` —— 把本地目录当作 ``ObjectStore`` 用，**零依赖**；
  宿主没配对象存储时的兜底、单机部署、测试替身都走它。

对象存储（S3 / COS / MinIO）走 extras，实现见后续版本；协议定义在
``kernel.storage.ObjectStore``，宿主也可以自己实现。
"""

from __future__ import annotations

from .local import LocalFileStore

__all__ = ("LocalFileStore",)
