"""``examples/ops_assistant`` 端到端自检。

这个样板是把教程 08/09/10 章装在一起跑，所以它坏了说明**装配层面**有问题——
那不是单章测试能发现的。最要紧的一条断言：中断时副作用没有发生。
"""

from __future__ import annotations

import pytest

from apexpilot.agentkit.approval import (
    ApprovalPolicy,
    ApprovalService,
    Decision,
    MemoryApprovalStore,
)
from apexpilot.agentkit.checkpoint import AlreadyResumedError
from ops_assistant.graph import build_engine, build_graph
from ops_assistant.models import ModelSet, ScriptedModel


def _models() -> ModelSet:
    """固定用脚本模型：测试不能因为开发机配了 API key 就真去花钱。"""
    return ModelSet(
        planner=ScriptedModel('["查日志", "查指标", "查变更"]', name="planner"),
        summarizer=ScriptedModel("需要处置：连接池打满", name="summarizer"),
        mock=True,
        label="mock:test",
    )


def _interrupted_run() -> tuple[object, object, object]:
    engine, checkpoints, interrupts = build_engine(_models(), thread_id="t-1")
    result = engine.run({"input": "api 变慢", "service": "api", "results": []})
    assert result.status == "interrupted"
    return engine, interrupts, result


def test_graph_has_expected_shape() -> None:
    graph = build_graph()
    assert graph.entry == "plan"
    assert {node.id for node in graph.nodes} == {"plan", "inspect", "decide", "gate"}
    # plan 同时连 inspect 与 decide：前者启动扇出，后者等所有分支回来
    assert ("plan", "inspect") in {(edge.source, edge.target) for edge in graph.edges}


def test_run_stops_at_gate_without_side_effect() -> None:
    """核心断言：敏感动作在批准之前**不能发生**。"""
    _, _, result = _interrupted_run()
    assert result.approval_id
    assert result.interrupt is not None
    assert result.interrupt.request == "重启 api 服务"
    # 闸门没通过 → 副作用一个都不能有
    assert result.state.get("acted") is not True
    assert "order_id" not in result.state


def test_all_dimensions_inspected_with_real_data() -> None:
    """三个维度都真查了，结论里带真实数字（不是模型编的）。"""
    _, _, result = _interrupted_run()
    findings = result.state["results"]
    assert [f["dimension"] for f in findings] == ["日志", "指标", "变更"]
    metrics_summary = next(f["summary"] for f in findings if f["dimension"] == "指标")
    assert "40/40" in metrics_summary  # 来自 METRICS 常量
    assert "2400ms" in metrics_summary


def test_resume_executes_once_after_approval() -> None:
    engine, interrupts, result = _interrupted_run()
    approvals = ApprovalService(interrupts, MemoryApprovalStore())
    approvals.open(result.approval_id, ApprovalPolicy(assignees=("alice",)))
    approvals.decide(result.approval_id, "alice", Decision.APPROVE, reason="已确认")

    resumed = engine.resume(result.approval_id)
    assert resumed.status == "done"
    assert resumed.state["acted"] is True
    assert resumed.state["order_id"] == "RESTART-api-0001"
    assert resumed.state["approved_by"] == "alice"

    # 同一条批准只能消费一次
    with pytest.raises(AlreadyResumedError):
        engine.resume(result.approval_id)


def test_pending_approval_cannot_resume() -> None:
    """没批就恢复 → 拒绝（CannotResumeError 家族）。"""
    engine, _, result = _interrupted_run()
    with pytest.raises(Exception, match="pending"):
        engine.resume(result.approval_id)
