"""跑一次完整的运维处置：排查 → 汇总 → 停下来等批准 → 恢复执行。

运行：``python -m ops_assistant``（在 sdk/ 目录下，或装好 examples 之后）

没有 ``OPENAI_API_KEY`` 也能跑完：工具调用是真的，只有「拆任务」和「说结论」两句
自然语言由脚本模型固定给出。
"""

from __future__ import annotations

import sys

from apexpilot.agentkit.approval import (
    ApprovalPolicy,
    ApprovalService,
    Decision,
    MemoryApprovalStore,
)

from .graph import build_engine, build_graph
from .models import build_models

INCIDENT = "api 服务变慢，连接数打满，帮我查一下原因，必要时重启"


def _line(title: str) -> None:
    print(f"\n{'=' * 68}\n{title}\n{'=' * 68}")


def main() -> int:
    models = build_models()
    graph = build_graph()
    engine, checkpoints, interrupts = build_engine(models)

    _line("装配")
    print(f"图      : {graph.id}（{len(graph.nodes)} 个节点，{len(graph.edges)} 条边）")
    print(f"模型    : {models.label}")
    print(f"存储    : 检查点 {type(checkpoints).__name__} / 审批 {type(interrupts).__name__}")
    print(f"输入    : {INCIDENT}")

    # ---------------------------------------------------------------- 1 执行
    _line("[1] 执行到敏感节点前")
    result = engine.run({"input": INCIDENT, "service": "api", "results": []})
    print(f"状态    : {result.status}（{result.steps} 步）")
    if result.status != "interrupted":
        print(f"预期 interrupted，实际 {result.status}——图配置有问题")
        return 1

    raw = result.state
    for finding in raw.get("results", []):
        print(f"  排查  : [{finding['dimension']}] {finding['summary']}")
    print(f"  汇总  : {raw.get('final', '')[:90]}")
    print(f"审批请求: {result.interrupt.request}")
    print(f"审批 ID : {result.approval_id}")
    payload = result.interrupt.payload
    print(f"待批理由: {payload.get('why')}")
    print("\n注意：此时**服务还没重启**——副作用在闸门之后，闸门没过就不会发生。")

    # ---------------------------------------------------------------- 2 批准
    _line("[2] 人工批准")
    approvals = ApprovalService(interrupts, MemoryApprovalStore())
    approvals.open(result.approval_id, ApprovalPolicy(assignees=("alice", "bob")))
    record = approvals.decide(
        result.approval_id, "alice", Decision.APPROVE, reason="确认连接池耗尽，批准重启"
    )
    print(f"结果    : {record.status.value} by {record.resolved_by}（{record.reason}）")

    # ---------------------------------------------------------------- 3 恢复
    _line("[3] 从检查点恢复执行")
    resumed = engine.resume(result.approval_id)
    print(f"状态    : {resumed.status}（{resumed.steps} 步）")
    print(f"动作    : {resumed.state.get('action')}")
    print(f"工单    : {resumed.state.get('order_id')}")
    print(f"批准人  : {resumed.state.get('approved_by')}（{resumed.state.get('approval_reason')}）")

    # ---------------------------------------------------------------- 4 只能一次
    _line("[4] 同一条批准再执行一次")
    try:
        engine.resume(result.approval_id)
    except Exception as exc:  # noqa: BLE001 - 演示：把异常名打出来就够
        print(f"{type(exc).__name__}: {exc}")
    else:
        print("没有报错——审批可以被重复消费，这是 bug")
        return 1

    _line("完成")
    print("这条链路说明了三件事：")
    print("  1. 高危动作在批准之前**没有执行**（副作用在闸门之后）")
    print("  2. 进程状态可以从检查点恢复（新进程也能继续，只要存储是共享的）")
    print("  3. 同一条批准只能消费一次（第二次直接拒绝）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
