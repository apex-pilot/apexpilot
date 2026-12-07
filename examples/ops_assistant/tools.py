"""运维助手的工具与数据。

结构上分两层，是有意的：

- ``_query_*`` 是纯函数，业务逻辑在这里，**可以直接调用**；
- ``query_*`` 是给模型看的 ``ToolSpec``（带 schema），由 ``@tool`` 包装得到。

本样板的排查节点直接调纯函数——模型决定「查哪个维度」，节点负责「真去查」。
要让模型自己挑工具，把 ``TOOLS`` 挂到 Agent 上即可（见 README）。

工具用模块级函数：第 12 章说过，子进程沙箱要求工具能按 ``module:qualname`` 重新 import，
闭包会被拒绝。
"""

from __future__ import annotations

from typing import Any

from apexpilot.agentkit import tool

# --------------------------------------------------------------------------- 数据

LOGS: dict[str, list[str]] = {
    "api": [
        "2026-12-07T01:12:03Z ERROR pool exhausted: 40/40 connections in use",
        "2026-12-07T01:12:04Z WARN  request queue depth 812",
        "2026-12-07T01:12:07Z ERROR timeout after 3000ms upstream=payments",
    ],
    "worker": [
        "2026-12-07T01:12:05Z INFO  consumed 1200 jobs, lag 3s",
    ],
}

METRICS: dict[str, dict[str, Any]] = {
    "api": {
        "p99_ms": 2400,
        "qps": 120,
        "error_rate": 0.031,
        "connections_used": 40,
        "connections_max": 40,
    },
    "worker": {"p99_ms": 180, "qps": 40, "error_rate": 0.001},
}

CHANGES: list[dict[str, Any]] = [
    {"at": "2026-12-06T23:40:00Z", "what": "deploy api v1.4.2", "by": "alice"},
    {"at": "2026-12-07T00:55:00Z", "what": "payments 侧限流阈值 200 -> 120", "by": "bob"},
]

# --------------------------------------------------------------------------- 纯函数


def _query_logs(service: str, level: str = "error", limit: int = 5) -> dict[str, Any]:
    """查服务最近的日志。

    Args:
        service: 服务名，如 api / worker
        level: 日志级别过滤（error / warn / info），空串表示不过滤
        limit: 最多返回多少条
    """
    lines = LOGS.get(service, [])
    if level:
        lines = [line for line in lines if level.upper() in line.upper()]
    return {"service": service, "level": level, "lines": lines[:limit], "total": len(lines)}


def _query_metrics(service: str) -> dict[str, Any]:
    """查服务的关键指标。

    Args:
        service: 服务名，如 api / worker
    """
    found = METRICS.get(service)
    if found is None:
        return {"service": service, "found": False}
    return {"service": service, "found": True, **found}


def _query_changes(service: str = "") -> dict[str, Any]:
    """查最近的发布与配置变更。

    Args:
        service: 可选，按服务名过滤
    """
    items = [c for c in CHANGES if not service or service in c["what"]]
    return {"count": len(items), "items": items}


# --------------------------------------------------------------------------- 给模型的包装

query_logs = tool(id="ops.logs", description="查服务最近的日志（按级别过滤）")(_query_logs)
query_metrics = tool(id="ops.metrics", description="查服务的关键指标")(_query_metrics)
query_changes = tool(id="ops.changes", description="查最近发布与配置变更")(_query_changes)

TOOLS = (query_logs, query_metrics, query_changes)

# --------------------------------------------------------------------------- 分发

DIMENSIONS = ("日志", "指标", "变更")


def run_dimension(task: str, service: str = "api") -> dict[str, Any]:
    """按子任务文本决定查哪个维度，返回一段结论。

    这里刻意不用模型：**工具调用是真的**，模型只负责「决定查什么」和「把结论说成人话」。
    否则接到假模型时工具根本不会被调用，样板就退化成一个空壳。
    """
    if "日志" in task:
        data = _query_logs(service, level="error")
        if not data["lines"]:
            return {"dimension": "日志", "summary": f"{service} 无 error 日志"}
        return {
            "dimension": "日志",
            "summary": f"{service} 有 {data['total']} 条 error，最新：{data['lines'][0][:80]}",
            "raw": data,
        }
    if "指标" in task:
        data = _query_metrics(service)
        if not data["found"]:
            return {"dimension": "指标", "summary": f"{service} 无指标数据"}
        ratio = data["connections_used"] / data["connections_max"]
        return {
            "dimension": "指标",
            "summary": (
                f"{service} p99={data['p99_ms']}ms qps={data['qps']} "
                f"连接占用 {data['connections_used']}/{data['connections_max']}（{ratio:.0%}）"
            ),
            "raw": data,
        }
    if "变更" in task:
        data = _query_changes(service)
        latest = data["items"][0] if data["items"] else None
        return {
            "dimension": "变更",
            "summary": f"最近 {data['count']} 次变更，最新：{latest['what'] if latest else '无'}",
            "raw": data,
        }
    # 认不出维度：不猜，如实说不知道
    return {"dimension": "未知", "summary": f"无法识别的排查维度：{task}"}
