"""OpenAPI 自动生成：注册 → 生成 → 查询与管理。

三个子模块的分工是「谁负责哪种事实」：

- :mod:`~apexpilot.gateway.openapi.models`：业务方写的**语义**（摘要、标签、Schema、错误）；
- :mod:`~apexpilot.gateway.openapi.registry`：**有哪些接口**（含版本、变更审计、覆盖度）；
- :mod:`~apexpilot.gateway.openapi.generator`：把上面两者推导成 OpenAPI **文档**。

它不生成第二份事实：路径与方法来自 ``Router``，漂移由
:meth:`OpenAPIRegistry.catalog` 报出来（未写文档 / 文档指向空处两个方向），
``build_document(require_routes=True)`` 则直接拒绝产出一份指向不存在端点的文档。
"""

from __future__ import annotations

from .generator import OPENAPI_VERSION, build_document
from .models import (
    HTTP_METHODS,
    ChangeEntry,
    ErrorDoc,
    OpenAPIInfo,
    OperationRecord,
    OperationSpec,
    path_parameters,
)
from .registry import (
    OpenAPIConflictError,
    OpenAPIError,
    OpenAPINotFoundError,
    OpenAPIRegistry,
)
from .routes import openapi_routes

__all__ = (
    "HTTP_METHODS",
    "OPENAPI_VERSION",
    "ChangeEntry",
    "ErrorDoc",
    "OpenAPIConflictError",
    "OpenAPIError",
    "OpenAPIInfo",
    "OpenAPINotFoundError",
    "OpenAPIRegistry",
    "OperationRecord",
    "OperationSpec",
    "build_document",
    "openapi_routes",
    "path_parameters",
)
