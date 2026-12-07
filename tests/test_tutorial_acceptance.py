"""tutorial 17 章验收的锚点：文档写过的行为，这里各有一条断言。

存在的理由：文档里的每一条「真实行为」（错误文案、边界、默认值）都是跑出来的，
但代码会继续演进。断言放在这里，实现一变就红，比人工复查文档可靠。

约定：**只断言文档承诺过的东西**，不断言实现细节。分节对应教程章号。
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from apexpilot.agentkit.agent import Agent
from apexpilot.agentkit.approval import (
    ApprovalMode,
    ApprovalPolicy,
    ApprovalService,
    Decision,
    MemoryApprovalStore,
    RejectAction,
    UnauthorizedApproverError,
)
from apexpilot.agentkit.checkpoint import (
    CannotResumeError,
    Checkpoint,
    CheckpointError,
    InterruptStatus,
    MemoryCheckpointStore,
    MemoryInterruptStore,
    PendingInterrupt,
    StaleInterruptError,
    plan_resume,
)
from apexpilot.agentkit.idempotency import idempotent
from apexpilot.agentkit.mcp import MCPClient, MCPToolError, StdioTransport, mcp_tools
from apexpilot.agentkit.message import Message
from apexpilot.agentkit.model import (
    BaseModelProvider,
    ModelCapabilities,
    ModelChunk,
    Usage,
)
from apexpilot.agentkit.replay import (
    DeterminismPolicy,
    MemoryTapeStore,
    TapeMode,
    TapeProvider,
    verify_replay,
)
from apexpilot.agentkit.sandbox import InProcessSandbox, Limits, SubprocessSandbox
from apexpilot.kernel import EdgeSpec, GraphSpec, NodeSpec
from apexpilot.kernel.metering import Meter
from apexpilot.kernel.plugin import PluginLoader, PluginStage
from apexpilot.kernel.policy import Principal
from apexpilot.kernel.scheduler import Cron, Interval, Job, MisfirePolicy, Scheduler
from apexpilot.modules.app import (
    AGENT_NODE_TYPE,
    AGGREGATE_NODE_TYPE,
    PLANNER_NODE_TYPE,
    App,
    AppAgent,
)
from apexpilot.modules.schedule import JobSpec, MemoryScheduleStore, ScheduleService

# --------------------------------------------------------------------------- 辅助


class Scripted(BaseModelProvider):
    """按调用顺序吐预设文本，用完后吐 fallback。记录每次被调用。"""

    def __init__(self, *texts: str, fallback: str = "子结果", tokens: int = 0) -> None:
        self.texts = list(texts)
        self.fallback = fallback
        self.tokens = tokens
        self.calls: list[tuple[Message, ...]] = []

    @property
    def model_id(self) -> str:
        return "fake:scripted"

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities()

    async def _astream(
        self, messages: Sequence[Any], *, tools: Sequence[Any] = (), **options: Any
    ) -> AsyncIterator[ModelChunk]:
        self.calls.append(tuple(messages))
        text = self.texts.pop(0) if self.texts else self.fallback
        yield ModelChunk(delta_text=text, finish_reason="stop", usage=Usage(self.tokens, 0))


def make_agent(name: str, model: BaseModelProvider) -> Agent:
    return Agent(name=name, instructions=f"你是 {name}", model=model)


def triage_app(plan_text: str, *, max_tasks: int = 4) -> tuple[App, Scripted, Scripted]:
    """planner → workers → aggregate 的最小可跑图（第 09 章）。"""
    plan_model = Scripted(plan_text)
    work_model = Scripted(fallback="该维度未见异常")
    agg_model = Scripted("结论：无异常")
    graph = GraphSpec(
        id="triage",
        nodes=(
            NodeSpec(
                id="plan",
                type=PLANNER_NODE_TYPE,
                config={"agent": "planner", "target": "work", "max_tasks": max_tasks},
            ),
            NodeSpec(
                id="work",
                type=AGENT_NODE_TYPE,
                config={
                    "agent": "worker",
                    "input_key": "input",
                    "output_key": "results",
                    "as_list": True,
                },
            ),
            NodeSpec(
                id="agg",
                type=AGGREGATE_NODE_TYPE,
                config={"agent": "summarizer", "items_key": "results", "output_key": "final"},
            ),
        ),
        edges=(
            EdgeSpec(source="plan", target="work"),
            EdgeSpec(source="plan", target="agg"),
            EdgeSpec(source="work", target="agg"),
        ),
        entry="plan",
    )
    import operator

    app = App(
        name="triage",
        graph=graph,
        agents=[
            AppAgent(name="planner", agent=make_agent("planner", plan_model)),
            AppAgent(name="worker", agent=make_agent("worker", work_model)),
            AppAgent(name="summarizer", agent=make_agent("summarizer", agg_model)),
        ],
        reducers={"results": operator.add},
    )
    return app, work_model, agg_model


def approval_kit(approval_id: str = "ap-1", **policy_kw: Any) -> tuple[ApprovalService, str]:
    """一条挂着策略的待审批（第 10 章）。"""
    interrupts = MemoryInterruptStore()
    interrupts.create(
        PendingInterrupt(
            approval_id=approval_id,
            thread_id="conv-1",
            checkpoint_version=1,
            node_id="restart_service",
            request="重启 api 服务",
        )
    )
    service = ApprovalService(interrupts, MemoryApprovalStore())
    service.open(approval_id, ApprovalPolicy(**policy_kw))
    return service, approval_id


# --------------------------------------------------------------------------- 08 会话与断点


def test_checkpoint_rejects_empty_stack() -> None:
    """文档 08：空栈意味着没有可恢复的位置，构造期就该拒。"""
    with pytest.raises(ValueError, match="stack 不能为空"):
        Checkpoint(thread_id="t", version=1, stack=(), state={})


def test_checkpoint_version_must_be_unique() -> None:
    """文档 08：版本号同线程内不可重复，不能覆盖历史。"""
    store = MemoryCheckpointStore()
    stack = ({"graph_id": "g", "node_id": "a", "path": []},)
    store.save(Checkpoint(thread_id="t", version=1, stack=stack, state={"x": 1}))
    with pytest.raises(CheckpointError, match="已存在"):
        store.save(Checkpoint(thread_id="t", version=1, stack=stack, state={"x": 2}))


def test_plan_resume_rejects_pending_approval() -> None:
    """文档 08/10：pending 的审批不能用于恢复。"""
    interrupts = MemoryInterruptStore()
    interrupts.create(
        PendingInterrupt(
            approval_id="ap-p",
            thread_id="t",
            checkpoint_version=1,
            node_id="n",
            request="r",
        )
    )
    checkpoints = MemoryCheckpointStore()
    checkpoints.save(Checkpoint(thread_id="t", version=1, stack=({"node_id": "n"},), state={}))
    with pytest.raises(CannotResumeError, match="pending"):
        plan_resume(checkpoints, interrupts, "ap-p")


def test_plan_resume_rejects_stale_checkpoint() -> None:
    """文档 08：fencing——检查点已推进到 v2，指向 v1 的旧审批作废。"""
    interrupts = MemoryInterruptStore()
    checkpoints = MemoryCheckpointStore()
    interrupts.create(
        PendingInterrupt(
            approval_id="ap-s",
            thread_id="t",
            checkpoint_version=1,
            node_id="n",
            request="r",
        )
    )
    service = ApprovalService(interrupts, MemoryApprovalStore())
    service.open("ap-s", ApprovalPolicy(assignees=("alice",)))
    service.decide("ap-s", "alice", Decision.APPROVE)
    assert service.request_of("ap-s") is not None

    checkpoints.save(Checkpoint(thread_id="t", version=1, stack=({"node_id": "n"},), state={}))
    checkpoints.save(Checkpoint(thread_id="t", version=2, stack=({"node_id": "n"},), state={}))
    with pytest.raises(StaleInterruptError, match="v1"):
        plan_resume(checkpoints, interrupts, "ap-s")


# --------------------------------------------------------------------------- 09 编排


def test_planner_fanout_matches_subtask_count() -> None:
    """文档 09：分支数量由模型输出在运行期决定。"""
    app, work_model, agg_model = triage_app('["查日志", "查指标", "查变更"]')
    result = app.run({"input": "api 变慢", "results": []})

    assert len(work_model.calls) == 3
    assert result.state["results"] == ["该维度未见异常"] * 3
    assert result.state["final"] == "结论：无异常"
    # 汇总只执行一次，不是每个分支一次
    assert len(agg_model.calls) == 1


def test_planner_rejects_over_limit() -> None:
    """文档 09：max_tasks 是硬上限，超了直接报错，**不是截断**。"""
    app, work_model, _ = triage_app('["a", "b", "c", "d", "e"]', max_tasks=2)
    with pytest.raises(Exception, match="超过上限 2"):
        app.run({"input": "任务", "results": []})
    assert work_model.calls == []  # 一个分支都没跑


# --------------------------------------------------------------------------- 10 审批


def test_any_mode_approves_on_first_vote() -> None:
    """文档 10：ANY = 任一可审批人批准即通过。"""
    service, ap = approval_kit(assignees=("alice", "bob"))
    record = service.decide(ap, "alice", Decision.APPROVE)
    assert record.status is InterruptStatus.APPROVED
    assert record.resolved_by == "alice"


def test_all_mode_requires_every_vote() -> None:
    """文档 10：ALL 第一票是中间态 pending，不是失败。"""
    service, ap = approval_kit(assignees=("alice", "bob"), mode=ApprovalMode.ALL)
    assert service.decide(ap, "alice", Decision.APPROVE).status is InterruptStatus.PENDING
    assert service.decide(ap, "bob", Decision.APPROVE).status is InterruptStatus.APPROVED


def test_all_mode_rejects_empty_assignees() -> None:
    """文档 10：空集合的「全部同意」恒真，会变成自动放行，构造期就拒。"""
    with pytest.raises(ValueError):
        ApprovalPolicy(mode=ApprovalMode.ALL)


def test_unauthorized_approver_is_rejected() -> None:
    """文档 10：不在名单里的人不能批，错误里带允许名单。"""
    service, ap = approval_kit(assignees=("alice",))
    with pytest.raises(UnauthorizedApproverError, match="mallory"):
        service.decide(ap, "mallory", Decision.APPROVE)


def test_reject_with_retry_flags_should_retry() -> None:
    """文档 10：on_reject=RETRY 时调用方不必自己翻策略。"""
    service, ap = approval_kit(assignees=("alice",), on_reject=RejectAction.RETRY)
    record = service.decide(ap, "alice", Decision.REJECT, reason="先查磁盘")
    assert record.status is InterruptStatus.REJECTED
    assert service.should_retry(ap) is True


# --------------------------------------------------------------------------- 11 定时


def test_cron_day_and_weekday_are_ored() -> None:
    """文档 11：日与周同时受限时取「或」，遵循 POSIX。"""
    base = datetime(2026, 12, 7, 1, 30, tzinfo=timezone.utc)
    nxt = Cron("0 0 1 * 1").next_after(base)
    assert nxt is not None
    # 12-07 之后最近的「1 号或周一」是 12-14（周一），不是等到 1 号
    assert nxt.date().isoformat() == "2026-12-14"


def test_cron_rejects_wrong_field_count() -> None:
    """文档 11：表达式写错在构造期暴露。"""
    with pytest.raises(Exception, match="5 个字段"):
        Cron("0 3 * *")


def test_misfire_skip_runs_once_all_catches_up() -> None:
    """文档 11：停机期间的错过，SKIP 只跑当前一次，ALL 逐个补。"""
    now = [datetime(2026, 12, 7, 1, 30, tzinfo=timezone.utc)]
    skip_runs: list[int] = []
    all_runs: list[int] = []

    skip_sched = Scheduler(clock=lambda: now[0])
    skip_sched.add(
        Job(
            job_id="j",
            schedule=Interval(60),
            handler=lambda: skip_runs.append(1),
            misfire=MisfirePolicy.SKIP,
        )
    )
    all_sched = Scheduler(clock=lambda: now[0])
    all_sched.add(
        Job(
            job_id="j",
            schedule=Interval(60),
            handler=lambda: all_runs.append(1),
            misfire=MisfirePolicy.ALL,
        )
    )

    now[0] = now[0] + timedelta(minutes=10)  # 停机 10 分钟
    assert len(skip_sched.tick()) == 1
    assert len(all_sched.tick()) == 10


def test_restore_reports_missing_handler_with_reason() -> None:
    """文档 11：跳过是 (job_id, 原因) 二元组，不是静默消失。"""
    store = MemoryScheduleStore()
    first = ScheduleService(Scheduler(), store)
    first.register_handler("inspect", lambda: None)
    first.add(JobSpec(job_id="inspect-5m", schedule="interval:300", handler_ref="inspect"))

    # 模拟重启：新调度器 + 新服务，但没有注册 handler
    restarted = ScheduleService(Scheduler(), store)
    report = restarted.restore()
    assert report.restored == ()
    assert report.ok is False
    job_id, reason = report.skipped[0]
    assert job_id == "inspect-5m"
    assert "未注册" in reason


async def test_idempotent_same_slot_runs_once() -> None:
    """文档 11：同一 slot 只真跑一次；换 slot 才会再跑。"""
    calls: list[str] = []

    @idempotent(key=lambda slot, **_: f"inspect:{slot}", ttl=3600)
    async def inspect(slot: str) -> str:
        calls.append(slot)
        return f"done-{slot}"

    a = await inspect("2026-12-07T03:00")
    b = await inspect("2026-12-07T03:00")
    c = await inspect("2026-12-07T03:05")
    assert len(calls) == 2
    assert a == b == "done-2026-12-07T03:00"
    assert c == "done-2026-12-07T03:05"


# --------------------------------------------------------------------------- 12 沙箱


def test_inprocess_enforces_only_wall_and_output() -> None:
    """文档 12：进程内实现只给了超时和输出截断，不是隔离。"""
    cap = InProcessSandbox().capabilities()
    assert cap.wall_seconds is True
    assert cap.max_output_bytes is True
    assert cap.cpu_seconds is False
    assert cap.network_isolated is False
    assert cap.filesystem_isolated is False


def test_unenforced_limits_are_explained_in_notes() -> None:
    """文档 12：任何一个 False 都必须有 note 说明原因（如 darwin 无内存上限）。"""
    cap = SubprocessSandbox().capabilities()
    unenforced = [
        name
        for name in ("memory_bytes", "network_isolated", "filesystem_isolated")
        if getattr(cap, name) is False
    ]
    assert unenforced, "这个实现预期至少有一项不强制"
    assert cap.notes, "不强制项必须有 note 说明原因"
    assert cap.summary().startswith(cap.isolation.value)


def test_limits_reject_non_positive() -> None:
    """文档 12：0 或负数不是「限制得紧」，是「一启动就死」。"""
    with pytest.raises(ValueError):
        Limits(cpu_seconds=0)


# --------------------------------------------------------------------------- 13 门面


def test_a2a_exposes_three_methods() -> None:
    """文档 13：A2A 只有 message/send + tasks/get + tasks/cancel。"""
    from apexpilot.gateway.a2a import METHODS

    assert METHODS == ("message/send", "tasks/get", "tasks/cancel")


def test_a2a_terminal_states_cannot_transition() -> None:
    """文档 13：三个终态出不去，只有 working ↔ input-required 互通。"""
    from apexpilot.gateway.a2a import ALLOWED_TRANSITIONS, TaskState

    terminal = (TaskState.CANCELED, TaskState.COMPLETED, TaskState.FAILED)
    for state in terminal:
        assert ALLOWED_TRANSITIONS[state] == frozenset()
    assert TaskState.WORKING in ALLOWED_TRANSITIONS[TaskState.INPUT_REQUIRED]
    assert TaskState.INPUT_REQUIRED in ALLOWED_TRANSITIONS[TaskState.WORKING]


# --------------------------------------------------------------------------- 14 计量


def _gateway(upstream: BaseModelProvider, *, limit: int, meter: Meter) -> Any:
    from apexpilot.gateway.model import (
        ModelGateway,
        ModelRoute,
        QuotaGrant,
        QuotaLimit,
        StaticQuotaPolicy,
    )

    return ModelGateway(
        [ModelRoute(name="smart", provider=upstream)],
        quota_policy=StaticQuotaPolicy(
            QuotaGrant(limits=(QuotaLimit(name="daily", tokens=limit),))
        ),
        meter=meter,
    )


async def test_quota_overshoots_once_then_rejects() -> None:
    """文档 14：准入只看已用量，不预估本次，所以最多超出一次调用的量。"""
    from apexpilot.gateway.model import QuotaExceededError

    me = Principal(subject_id="alice")
    gw = _gateway(Scripted(tokens=30), limit=100, meter=Meter())
    allowed = 0
    for _ in range(4):
        await gw.ainvoke(me, "smart", [Message.user("hi")])
        allowed += 1
    assert allowed == 4
    assert gw.quota_state(me)[0].used == 120  # 第 4 次放行后超了 20
    with pytest.raises(QuotaExceededError, match="120 / 上限 100"):
        await gw.ainvoke(me, "smart", [Message.user("hi")])


async def test_failed_call_is_metered_not_ok() -> None:
    """文档 14：失败也要留痕，否则「某个路由总在报错」看不出来。"""

    class Boom(BaseModelProvider):
        @property
        def model_id(self) -> str:
            return "fake:boom"

        @property
        def capabilities(self) -> ModelCapabilities:
            return ModelCapabilities()

        async def _astream(
            self, messages: Sequence[Any], *, tools: Sequence[Any] = (), **options: Any
        ) -> AsyncIterator[ModelChunk]:
            raise RuntimeError("上游 502")
            yield ModelChunk(delta_text="", finish_reason="stop")  # pragma: no cover

    meter = Meter(max_events=10)
    gw = _gateway(Boom(), limit=1000, meter=meter)
    with pytest.raises(RuntimeError):
        await gw.ainvoke(Principal(subject_id="bob"), "smart", [Message.user("hi")])

    events = meter.history()
    assert len(events) == 1
    assert events[0].ok is False
    assert events[0].name == "smart"


def test_duplicate_route_name_rejected() -> None:
    """文档 14：静默覆盖会让「指向哪个 provider」取决于装配顺序。"""
    from apexpilot.gateway.model import ModelGateway, ModelRoute

    with pytest.raises(ValueError, match="路由名重复"):
        ModelGateway(
            [ModelRoute(name="a", provider=Scripted()), ModelRoute(name="a", provider=Scripted())]
        )


# --------------------------------------------------------------------------- 15 插件


def _plugin_app() -> Any:
    from apexpilot.kernel import Settings, create_app

    return create_app(Settings(app_name="tutorial-acceptance").validate())


def test_good_plugin_loads() -> None:
    """文档 15：合格插件装上。注意声明的 id 与注册后的 id 不同（见文档 15.1）。"""
    report = PluginLoader(_plugin_app()).load("plugin_fixtures.good")
    assert report.ok is True
    assert report.stage is None
    # 插件里声明的是 module:fixture_good.echo，注册后规范化为下划线形式
    assert report.tools == ("module_fixture_good__echo",)


def test_broken_plugin_leaves_no_residue() -> None:
    """文档 15：register 中途抛异常要回滚，不能留半成品。"""
    app = _plugin_app()
    loader = PluginLoader(app)
    assert loader.load("plugin_fixtures.good").ok is True
    # 注册表里存的是插件声明的原始 id（带冒号）
    assert app.ctx.tool_registry.find("module:fixture_good.echo") is not None

    report = loader.load("plugin_fixtures.boom")
    assert report.ok is False
    assert report.stage is PluginStage.REGISTER
    assert "已回滚" in report.remedy
    # boom 先注册了 first 才抛异常；回滚后它不该在，已装好的也不受影响
    assert app.ctx.tool_registry.find("module:fixture_boom.first") is None
    assert app.ctx.tool_registry.find("module:fixture_good.echo") is not None


def test_duplicate_module_id_rejected() -> None:
    """文档 15：同名拒绝不覆写。"""
    loader = PluginLoader(_plugin_app())
    assert loader.load("plugin_fixtures.good").ok is True
    report = loader.load("plugin_fixtures.good")
    assert report.ok is False
    assert report.stage is PluginStage.DUPLICATE


# --------------------------------------------------------------------------- 16 MCP 与回放

FAKE_SERVER = Path(__file__).parent / "_fake_mcp_server.py"


async def test_mcp_tools_are_namespaced() -> None:
    """文档 16：工具 id 是 mcp:<client.name>.<远端工具名>。"""
    transport = StdioTransport([sys.executable, str(FAKE_SERVER)])
    async with MCPClient(transport, name="ops") as client:
        specs = await mcp_tools(client)
        ids = [spec.id for spec in specs]
    assert "mcp:ops.echo" in ids
    assert all(item.startswith("mcp:ops.") for item in ids)


async def test_mcp_tool_error_is_business_failure() -> None:
    """文档 16：isError 是工具的正常回复，不是协议故障。"""
    transport = StdioTransport([sys.executable, str(FAKE_SERVER)])
    async with MCPClient(transport, name="ops") as client:
        with pytest.raises(MCPToolError, match="fail"):
            await client.call_tool("fail")


async def test_tape_replay_does_not_call_provider() -> None:
    """文档 16：回放时真实调用次数不增加。"""
    store = MemoryTapeStore()
    real = Scripted(fallback="巡检结论：正常")
    recorder = TapeProvider(real, store, mode=TapeMode.RECORD)
    recorded = await recorder.ainvoke([Message.user("查一下 api")])
    assert len(real.calls) == 1

    replayer = TapeProvider(None, store, mode=TapeMode.REPLAY, model_id="fake:scripted")
    replayed = await replayer.ainvoke([Message.user("查一下 api")])
    assert len(real.calls) == 1  # 没有再打供应商
    assert replayed.message.content == recorded.message.content


def test_tape_replay_requires_model_id() -> None:
    """文档 16：回放时 wrapped 为 None，model_id 推不出来，必须显式给。"""
    with pytest.raises(TypeError, match="model_id 不能为空"):
        TapeProvider(None, MemoryTapeStore(), mode=TapeMode.REPLAY)


def test_verify_replay_flags_missing_node() -> None:
    """文档 16：缺节点也算不一致——说明重跑没跑到那一步。"""
    report = verify_replay({"plan": {"n": 1}, "work": {"r": ["a"]}}, {"plan": {"n": 1}})
    assert report.ok is False
    assert report.missing_in_replay == ("work",)


def test_verify_replay_ignores_declared_noise() -> None:
    """文档 16：时间戳这类噪声用 ignore 排除，其余仍参与比较。"""
    policy = DeterminismPolicy(ignore=frozenset({"ts"}))
    assert (
        verify_replay({"a": {"ts": "T1", "v": 1}}, {"a": {"ts": "T2", "v": 1}}, policy=policy).ok
        is True
    )
    assert (
        verify_replay({"a": {"ts": "T1", "v": 1}}, {"a": {"ts": "T2", "v": 2}}, policy=policy).ok
        is False
    )
