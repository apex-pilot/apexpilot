"""把记忆暴露给 Agent 的两个工具。

**为什么是工具而不是自动抽取**：自动抽取是每轮多一次 LLM 调用、错误静默（直到
几天后 Agent 自信地说出过时结论）、且无法审计。做成工具后，「记不记」由模型在
对话中自己判断，成本只发生在需要的时候，而且每次写入都有完整 trace。

工具是工厂生成的（``make_tools(service)``）而不是模块级函数：它们要绑定到一个
具体的 ``MemoryService`` 实例上，而实例是宿主装配时注入的。
"""

from __future__ import annotations

import json
from typing import Any

from apexpilot.agentkit import tool
from apexpilot.kernel import MemoryError, MemoryScope

from .manifest import MANIFEST
from .service import MemoryService

__all__ = ("make_tools",)

_SCOPE_DOC = "分域类型：app / tenant / user / thread"


def make_tools(service: MemoryService) -> tuple[Any, ...]:
    """生成绑定到 ``service`` 的工具集。"""

    @tool(
        id=f"module:{MANIFEST.id}.remember",
        description=(
            "记住一条关于某个主体的确定事实。同 scope+kind+key 再次调用是覆盖，不是追加。"
        ),
    )
    async def remember(
        scope_type: str,
        scope_id: str,
        kind: str,
        key: str,
        value_json: str,
        text: str | None = None,
    ) -> dict[str, Any]:
        """写入一条记忆。

        Args:
            scope_type: 分域类型：app / tenant / user / thread
            scope_id: 具体实体 id（app_id / tenant_id / user_id / thread_id）
            kind: 分类，如 fact / preference / summary
            key: 该 scope+kind 内唯一的键
            value_json: 记忆内容的 JSON 文本，如 {"city": "杭州"}
            text: 供语义召回的句子；不给则只能精确取回
        """
        try:
            value = json.loads(value_json)
        except (TypeError, ValueError) as exc:
            raise MemoryError(f"value_json 不是合法的 JSON：{exc}") from exc
        entry = await service.put(
            MemoryScope(scope_type, scope_id), kind, key, value, text=text
        )
        return {"kind": entry.kind, "key": entry.key, "version": entry.version}

    @tool(
        id=f"module:{MANIFEST.id}.recall",
        description="按语义或字面召回某个主体已记住的内容，返回最相关的几条。",
    )
    async def recall(
        scope_type: str,
        scope_id: str,
        query: str,
        kind: str | None = None,
        top_k: int = 5,
    ) -> dict[str, Any]:
        """召回记忆。

        Args:
            scope_type: 分域类型：app / tenant / user / thread
            scope_id: 具体实体 id
            query: 要回忆的内容
            kind: 只在这一分类里找，不给则全部
            top_k: 最多返回几条
        """
        hits = await service.recall(
            query, MemoryScope(scope_type, scope_id), kind=kind, top_k=top_k
        )
        return {
            "hits": [
                {
                    "kind": hit.entry.kind,
                    "key": hit.entry.key,
                    "value": hit.entry.value,
                    "score": round(hit.score, 6),
                }
                for hit in hits
            ]
        }

    return (remember, recall)
