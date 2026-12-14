"""图执行器：栈式主循环 + 线程池并行 + 可恢复中断。

与 spike 版本的关键差别（都是 spike 得出的结论）：

1. 实现按 **type** 取自 :class:`NodeRegistry`，不是按 node id
2. 路由走 :class:`RouterRegistry` 里注册的函数，**不求值任何字符串**
3. 中断用**执行栈**做 checkpoint，恢复只重跑栈顶节点
4. 并发分支有 ``on_branch_error`` 三策略，且错误一定带分支标识

刻意不做：持久化、流式、节点级超时——这些属于 T16/T17 与工程件。
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Mapping, Optional

from apexpilot.kernel.audit import Actor, AuditEvent, AuditSink, ResourceRef
from apexpilot.kernel.graph import EdgeSpec, GraphSpec, GraphValidator, NodeSpec

from ..checkpoint import (
    Checkpoint,
    CheckpointStore,
    InterruptStatus,
    InterruptStore,
    PendingInterrupt,
    new_approval_id,
    plan_resume,
)
from ..checkpoint.errors import UnknownThreadError
from ..state import State, fingerprint, merge_value
from .config_schema import validate_config
from .control import Command, FanOut, NodeInterrupt, OnBranchError, SendBatch
from .errors import (
    EngineError,
    LoopDetectedError,
    NodeExecutionError,
    NodeVersionError,
    NoRouteError,
    UnknownNodeTypeError,
    UnknownRouterError,
    UnsupportedConfigError,
)
from .events import (
    CANCEL,
    FANOUT,
    INTERRUPT,
    NODE_END,
    NODE_ERROR,
    NODE_START,
    RESUME,
    RUN_END,
    RUN_START,
    EventSink,
    event_scope,
)
from .registry import NodeRegistry, RouterRegistry
from .runcontrol import (
    CancelRequest,
    RunCancelled,
    RunControlStore,
    RunState,
    reset_cancel_scope,
    set_cancel_scope,
)
from .runtime import runtime_scope

__all__ = ("Engine", "RunResult", "InterruptInfo", "BranchError", "Reducer")

Reducer = Callable[[Any, Any], Any]

_log = logging.getLogger(__name__)

#: 并发分支的上限。超过它说明图设计有问题（或该用队列而不是线程）。
_MAX_WORKERS = 8


@dataclass(frozen=True)
class BranchError:
    """``best_effort`` 模式下单个分支的失败记录。"""

    branch: str
    error: NodeExecutionError


@dataclass(frozen=True)
class InterruptInfo:
    node_id: str
    request: str
    payload: dict[str, Any]
    path: tuple[str, ...]
    stack_depth: int = 1


@dataclass
class RunResult:
    """执行结果。``status`` 为 ``done_with_errors`` 时 ``errors`` 必然非空。"""

    status: Literal["done", "interrupted", "done_with_errors", "cancelled"]
    state: State
    path: tuple[str, ...]
    steps: int
    elapsed: float = 0.0
    stack_depth: int = 1
    interrupt: InterruptInfo | None = None
    #: 取消时带上是"谁因为什么"停的；``status == "cancelled"`` 时必然非空
    cancel: Optional[CancelRequest] = None
    errors: tuple[BranchError, ...] = ()
    #: 已配置持久化时，中断后返回的审批 ID——用它调 :meth:`Engine.resume`
    approval_id: str | None = None
    _checkpoint: dict[str, Any] = field(default_factory=dict, repr=False)

    def checkpoint(self) -> dict[str, Any]:
        """可 JSON 序列化的检查点：``{"stack": [...], "state": {...}}``。"""
        return self._checkpoint


@dataclass
class _Frame:
    graph: GraphSpec
    node_id: str
    path: list[str] = field(default_factory=list)


class Engine:
    """一张图 + 一套注册表的执行器。

    构造即校验：类型、版本、config、路由、子图任何一项不合格都在装配期报错，
    不把问题推到第一次执行。
    """

    def __init__(
        self,
        graph: GraphSpec,
        nodes: NodeRegistry,
        routers: RouterRegistry,
        *,
        subgraphs: Mapping[str, GraphSpec] | None = None,
        reducers: Mapping[str, Reducer] | None = None,
        max_steps: int = 100,
        loop_window: int = 3,
        checkpoints: CheckpointStore | None = None,
        interrupts: InterruptStore | None = None,
        thread_id: str = "default",
        node_checkpoints: bool = False,
        control: RunControlStore | None = None,
        audit_sink: AuditSink | None = None,
    ) -> None:
        self._graph = graph
        self._nodes = nodes
        self._routers = routers
        self._subgraphs = dict(subgraphs or {})
        self._reducers = dict(reducers or {})
        self._max_steps = max_steps
        self._loop_window = loop_window
        self._checkpoints = checkpoints
        self._interrupts = interrupts
        self._thread_id = thread_id
        self._node_checkpoints = node_checkpoints
        #: 取消信号落点。不给就**没有**取消能力——不假装支持（同进程事件在多副本下必然失效）
        self._control = control
        self._audit_sink = audit_sink
        if (checkpoints is None) != (interrupts is None):
            raise EngineError(
                "checkpoints 与 interrupts 必须同时提供或同时省略——只给一半会导致「能存不能恢复」"
            )
        if node_checkpoints and checkpoints is None:
            raise EngineError(
                "node_checkpoints=True 需要 checkpoints 存储——节点级检查点没有落点等于空承诺"
            )

        self._graphs: dict[str, GraphSpec] = {graph.id: graph}
        self._specs: dict[tuple[str, str], NodeSpec] = {}
        self._edges: dict[tuple[str, str], list[EdgeSpec]] = {}

        graphs = [graph, *self._subgraphs.values()]
        for item in graphs:
            GraphValidator().validate(item)
            self._graphs[item.id] = item
            for node in item.nodes:
                self._specs[(item.id, node.id)] = node
            for edge in item.edges:
                self._edges.setdefault((item.id, edge.source), []).append(edge)

        self.validate()

    # ------------------------------------------------------------ 只读属性
    @property
    def thread_id(self) -> str:
        return self._thread_id

    @property
    def node_checkpoints(self) -> bool:
        """是否在每个节点边界落检查点。事件流要靠它为「断线续跑」提供恢复点。"""
        return self._node_checkpoints

    @property
    def interrupts(self) -> InterruptStore | None:
        """待审批存储。与 ``checkpoints`` **成对**存在：只给一半会在构造期就报错。"""
        return self._interrupts

    @property
    def checkpoints(self) -> CheckpointStore | None:
        return self._checkpoints

    # ------------------------------------------------------------ 装配期校验
    def validate(self) -> None:
        """一次性把所有装配问题查出来，按图报错。"""
        for graph in self._graphs.values():
            for node in graph.nodes:
                # 子图节点：类型必须已登记为子图，不需要实现函数
                if node.type in self._subgraphs:
                    continue
                if node.type not in self._nodes.types():
                    raise UnknownNodeTypeError(node.id, node.type, self._nodes.types())
                decl = self._nodes.decl(node.type)
                if node.version not in decl.versions:
                    raise NodeVersionError(
                        node_id=node.id,
                        node_type=node.type,
                        wanted=node.version,
                        supported=decl.versions,
                        provider=self._nodes.app_id or "未知模块",
                    )
                problems = validate_config(node.config, self._nodes.schema(node.type))
                if problems:
                    raise UnsupportedConfigError(node.id, node.type, problems)

            for edge in graph.edges:
                if edge.router is not None and not self._routers.has(edge.router):
                    raise UnknownRouterError(edge.router, self._routers.names())

    # ------------------------------------------------------------ 事件
    def _emit(
        self,
        sink: EventSink | None,
        event_type: str,
        payload: Mapping[str, Any],
        checkpoint: Mapping[str, Any] | None = None,
    ) -> int:
        """发一条事件。

        sink 出问题只记日志：观察者（日志采集、前端推送）故障不该毁掉业务执行。
        这条兜底必须留在引擎侧——不能指望每个 sink 实现都记得包 try。
        """
        if sink is None:
            return -1
        try:
            return sink(event_type, payload, checkpoint)
        except Exception:  # noqa: BLE001 - 事件通道故障不得影响执行
            _log.warning("事件 sink 处理 %s 失败，已忽略", event_type, exc_info=True)
            return -1

    def _current_version(self, thread_id: str) -> int:
        """本线程当前的最新检查点版本；没有存储或没有历史时返回 0。"""
        if self._checkpoints is None:
            return 0
        try:
            return self._checkpoints.latest(thread_id).version
        except UnknownThreadError:
            return 0

    def _commit_node(
        self,
        sink: EventSink | None,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        snapshot: Mapping[str, Any] | None,
        version: int,
        thread_id: str,
    ) -> int:
        """提交一条节点事件，按需把状态快照一起原子落库。

        有 sink：交给它完成「事件 + 检查点」的原子提交——原子性怎么保证是存储层的事，
        引擎不该知道（内存版靠锁，SQL 版靠事务）。

        没 sink 但开了节点级检查点：自己存。这样不开事件流也能验证持久化语义，
        代价是这两件事不原子——但那种配置下本来就没有消费者会看到事件，不存在对账问题。
        """
        if sink is not None:
            return self._emit(sink, event_type, payload, snapshot)
        if snapshot is not None and self._checkpoints is not None:
            self._checkpoints.save(
                Checkpoint(
                    thread_id=thread_id,
                    version=version,
                    stack=tuple(snapshot["stack"]),
                    state=dict(snapshot["state"]),
                )
            )
        return -1

    # ------------------------------------------------------------ 执行
    def run(
        self,
        state: State | None = None,
        *,
        runtime: Mapping[str, Any] | None = None,
        resume: Mapping[str, Any] | None = None,
        on_event: EventSink | None = None,
        run_id: str | None = None,
        deadline: float | None = None,
        thread_id: str | None = None,
        max_steps: int | None = None,
    ) -> RunResult:
        """跑一次。

        :param runtime: 这次运行的外部依赖（模型客户端、会话对象、取消句柄……）。
            **不进检查点**，恢复时要重新传；节点用 :func:`~.runtime.runtime_get`
            取。与 ``NodeSpec.config`` 的区别见 :mod:`apexpilot.agentkit.engine.runtime`。
        :param run_id: 这次执行的标识，取消就用它（默认取 ``thread_id``）。
            **同一 thread 并发跑两次必须显式传不同的 run_id**，否则取消会串台。
        :param deadline: 软超时（秒）。到点后在**下一个节点边界**转成取消——不打断
            正在跑的节点，理由见 :mod:`apexpilot.agentkit.engine.runcontrol`。
        :param thread_id: 本次运行落在哪个线程（检查点、待审批按它归档）。默认取构造期的
            ``thread_id``；**一个引擎服务多个会话时必须逐次传**，否则所有会话的图状态会
            写进同一个线程：``/compact`` 读不到自己的快照，会话之间还会互相污染。
        :param max_steps: 本次运行的步数预算，覆盖构造期的 ``max_steps``。宿主按轮次动态
            调整预算时用它；**别改构造期值**——一个引擎实例被多个会话共享，写到 ``self``
            上会让并发会话盯同一个计数器。不传就沿用构造期值。

        执行期间 sink 与 runtime 都放在上下文里：节点与工具用 :func:`~.events.emit`
        发业务事件、用 :func:`~.runtime.runtime_get` 取外部依赖，不必自己持有。
        """
        if max_steps is not None and max_steps < 1:
            raise ValueError(f"max_steps 至少为 1，当前为 {max_steps!r}")
        with event_scope(on_event), runtime_scope(runtime):
            return self._run(
                state,
                resume=resume,
                on_event=on_event,
                run_id=run_id,
                deadline=deadline,
                thread_id=thread_id,
                max_steps=max_steps,
            )

    def _run(
        self,
        state: State | None = None,
        *,
        resume: Mapping[str, Any] | None = None,
        on_event: EventSink | None = None,
        run_id: str | None = None,
        deadline: float | None = None,
        thread_id: str | None = None,
        max_steps: int | None = None,
    ) -> RunResult:
        started = time.perf_counter()
        # 线程号逐次解析（构造期值只是默认）：解析一次、往下传，运行期不再判断。
        resolved_thread_id = str(thread_id or self._thread_id)
        resolved_run_id = str(run_id or resolved_thread_id)
        deadline_at = time.perf_counter() + deadline if deadline is not None else None
        if self._control is not None:
            self._control.set_state(resolved_run_id, RunState.RUNNING)
        steps = 0
        # 步数预算：本次传入的覆盖值优先，否则用构造期默认（口径与异步版一致）
        budget = max_steps if max_steps is not None else self._max_steps
        trace: list[str] = []
        seen: dict[tuple[str, str], list[str]] = {}

        if resume is None:
            stack = [_Frame(self._graph, self._graph.entry, [])]
            work = dict(state or {})
        else:
            stack = [
                _Frame(self._graphs[raw["graph_id"]], raw["node_id"], list(raw["path"]))
                for raw in resume["stack"]
            ]
            top = stack[-1]
            if top.path and top.path[-1] == top.node_id:
                top.path.pop()  # 被打断的节点会重跑
            work = dict(resume["state"])
            trace = [f["graph_id"] + ":" + n for f in resume["stack"] for n in f["path"]]

        branch_errors: list[BranchError] = []
        version_cursor = self._current_version(resolved_thread_id)

        self._emit(
            on_event,
            RUN_START,
            {
                "graph_id": self._graph.id,
                "thread_id": resolved_thread_id,
                "entry": self._graph.entry,
                "resumed": resume is not None,
                "stack_depth": len(stack),
            },
        )

        while True:
            frame = stack[-1]
            # 协作点 1：节点边界。放在 steps 计数与 trace 之前——被取消的节点不算"执行过"
            pending = self._pending_cancel(resolved_run_id, deadline_at, deadline)
            if pending is not None:
                return self._cancelled(
                    pending,
                    work=work,
                    trace=trace,
                    steps=steps,
                    started=started,
                    stack=stack,
                    on_event=on_event,
                    thread_id=resolved_thread_id,
                )
            if steps >= budget:
                raise LoopDetectedError(
                    frame.node_id, tuple(trace), f"超过步数预算 {budget}"
                )
            steps += 1
            frame.path.append(frame.node_id)
            trace.append(frame.node_id)

            key = (frame.graph.id, frame.node_id)
            fingerprint = _fingerprint(work)
            history = seen.setdefault(key, [])
            if fingerprint in history:
                raise LoopDetectedError(
                    frame.node_id, tuple(trace), f"状态指纹 {fingerprint[:8]} 重复（无状态推进）"
                )
            history.append(fingerprint)
            if len(history) > self._loop_window:
                history.pop(0)

            spec = self._specs[key]
            # 检查点落在节点**开始之前**，记录「当前状态 + 栈顶即将执行」。
            # 这样恢复时重跑的是栈顶那个没做完的节点，已完成的节点一个都不会重跑。
            # 反过来（节点做完再存）会让恢复把刚做完的那个重做一遍——
            # 语义上看似等价，实际上重复执行有副作用的节点（发消息、扣款）就是事故。
            start_snapshot = _checkpoint(stack, work) if self._node_checkpoints else None
            if start_snapshot is not None:
                version_cursor += 1
            self._commit_node(
                on_event,
                NODE_START,
                {
                    "node_id": frame.node_id,
                    "node_type": spec.type,
                    "graph_id": frame.graph.id,
                    "step": steps,
                    "depth": len(stack),
                    "checkpoint_version": version_cursor,
                },
                snapshot=start_snapshot,
                version=version_cursor,
                thread_id=resolved_thread_id,
            )

            # 子图：压栈。也要发 node_end，否则 node_start 没有配对项，
            # 消费方按「成对」统计节点耗时会漏掉所有子图入口。
            if spec.type in self._subgraphs:
                sub = self._subgraphs[spec.type]
                self._emit(
                    on_event,
                    NODE_END,
                    {
                        "node_id": frame.node_id,
                        "step": steps,
                        "changed_keys": [],
                        "checkpoint_version": version_cursor,
                        "entered_subgraph": sub.id,
                    },
                )
                stack.append(_Frame(sub, sub.entry))
                continue

            impl = self._nodes.resolve(spec.type)
            # 协作点 2：把取消请求放进上下文，节点内的 check_cancelled() 才看得见它
            scope = set_cancel_scope(self._cancel_probe(resolved_run_id))
            try:
                out = impl(spec.config, work)
            except RunCancelled as signal:
                # 节点自己发现"该停了"：它比边界检查更及时，且停在一个干净的批次之间
                return self._cancelled(
                    signal.request,
                    work=work,
                    trace=trace,
                    steps=steps,
                    started=started,
                    stack=stack,
                    on_event=on_event,
                    thread_id=resolved_thread_id,
                )
            except NodeInterrupt as signal:
                version_cursor += 1
                checkpoint = _checkpoint(stack, work)
                approval_id = self._persist(
                    checkpoint,
                    frame.node_id,
                    signal.request,
                    signal.payload,
                    version=version_cursor,
                    thread_id=resolved_thread_id,
                )
                self._emit(
                    on_event,
                    INTERRUPT,
                    {
                        "node_id": frame.node_id,
                        "step": steps,
                        "approval_id": approval_id,
                        "request": signal.request,
                        "checkpoint_version": version_cursor,
                    },
                )
                self._emit(
                    on_event,
                    RUN_END,
                    {
                        "status": "interrupted",
                        "steps": steps,
                        "elapsed": time.perf_counter() - started,
                        "checkpoint_version": version_cursor,
                    },
                )
                if self._control is not None:
                    self._control.set_state(resolved_run_id, RunState.FINISHED)
                return RunResult(
                    status="interrupted",
                    state=dict(work),
                    path=tuple(trace),
                    steps=steps,
                    elapsed=time.perf_counter() - started,
                    stack_depth=len(stack),
                    approval_id=approval_id,
                    interrupt=InterruptInfo(
                        node_id=frame.node_id,
                        request=signal.request,
                        payload=signal.payload,
                        path=tuple(trace),
                        stack_depth=len(stack),
                    ),
                    _checkpoint=checkpoint,
                )
            except Exception as exc:  # noqa: BLE001 - 统一包装成可定位错误
                self._emit(
                    on_event,
                    NODE_ERROR,
                    {
                        "node_id": frame.node_id,
                        "step": steps,
                        "error_type": type(exc).__name__,
                        "message": str(exc),
                    },
                )
                raise NodeExecutionError(frame.node_id, tuple(trace), exc) from exc
            finally:
                # 必须复位：上下文是协程/线程共享的，漏掉一次会让"下一次执行"误以为已被取消
                reset_cancel_scope(scope)

            # 节点执行成功。这里**不落检查点**：恢复点已经由本轮的 node_start 建立，
            # 对应的状态是「这个节点还没跑」；若在此再存一个「已跑完」的版本，
            # 恢复时就分不清该重跑还是该跳过。node_end 只负责告诉观察者结果。
            self._emit(
                on_event,
                NODE_END,
                {
                    "node_id": frame.node_id,
                    "step": steps,
                    "changed_keys": sorted(out.keys()) if isinstance(out, Mapping) else [],
                    "checkpoint_version": version_cursor,
                },
            )

            if isinstance(out, (FanOut, SendBatch)):
                items, strategy = _parallel_items(out)
                self._emit(
                    on_event,
                    FANOUT,
                    {
                        "node_id": frame.node_id,
                        "step": steps,
                        "branches": [target for target, _ in items],
                        "strategy": strategy,
                    },
                )
                delta, errors = self._run_parallel(
                    items, frame.graph, work, strategy, tuple(trace), on_event,
                    max_steps=budget,
                )
                # delta 是「已按 reducer 合并完全部并行分支」的结果，直接叠上
                work.update(delta)
                branch_errors.extend(errors)
                nxt = self._route(frame.graph, spec, work, exclude=frozenset(t for t, _ in items))
            elif isinstance(out, Command):
                work.update(out.update)
                nxt = out.goto
            else:
                # 串行节点整体覆盖；reducers 只作用于并行分支的归并（以及子图输出）。
                # 需要「追加而不是覆盖」时由节点自己读旧值再拼——这让节点对
                # 自己的状态形状负全责，也避免同一份值在两层被合并两次。
                if isinstance(out, Mapping):
                    work.update(out)
                nxt = self._route(frame.graph, spec, work)

            if nxt is not None:
                frame.node_id = nxt
                continue

            follow = self._pop_level(stack, work)
            if follow is None:
                # 协作点 3：结束前再看一眼。最后一个节点执行期间到达的取消，不能被
                # 「结果已经产出」悄悄吞掉——用户点了取消却看到"完成"，比慢一点更糟
                pending = self._pending_cancel(resolved_run_id, deadline_at, deadline)
                if pending is not None:
                    return self._cancelled(
                        pending,
                        work=work,
                        trace=trace,
                        steps=steps,
                        started=started,
                        stack=stack,
                        on_event=on_event,
                        thread_id=resolved_thread_id,
                    )
                status = "done_with_errors" if branch_errors else "done"
                if self._control is not None:
                    self._control.set_state(resolved_run_id, RunState.FINISHED)
                self._emit(
                    on_event,
                    RUN_END,
                    {
                        "status": status,
                        "steps": steps,
                        "elapsed": time.perf_counter() - started,
                        "checkpoint_version": version_cursor,
                    },
                )
                return RunResult(
                    status=status,
                    state=dict(work),
                    path=tuple(trace),
                    steps=steps,
                    elapsed=time.perf_counter() - started,
                    stack_depth=1,
                    errors=tuple(branch_errors),
                    _checkpoint=_checkpoint(stack, work),
                )
            stack[-1].node_id = follow

    def resume(
        self,
        approval_id: str,
        *,
        runtime: Mapping[str, Any] | None = None,
        on_event: EventSink | None = None,
        allow_rejected: bool = False,
    ) -> RunResult:
        """按审批 ID 恢复执行。

        顺序固定：查审批 → **fencing 校验**（该检查点必须仍是最新版本）→ 加载 →
        从栈顶重跑。任何一步不满足都报错，不自动挑「最接近」的版本。

        ``runtime`` 必须重新传：它不进检查点（连接对象不能跨进程复用，见
        :mod:`apexpilot.agentkit.engine.runtime`）。
        """
        if self._checkpoints is None or self._interrupts is None:
            raise EngineError("没有配置 checkpoint/interrupt 存储，无法按审批 ID 恢复")
        allowed: tuple[InterruptStatus, ...] = (
            (InterruptStatus.APPROVED, InterruptStatus.REJECTED)
            if allow_rejected
            else (InterruptStatus.APPROVED,)
        )
        plan = plan_resume(self._checkpoints, self._interrupts, approval_id, allowed=allowed)
        # 认领：同一条审批只能执行一次。放在「查完、开始跑之前」是有意的——
        # 执行中途失败也不退还，因为审批授权的是「发生一次副作用」，
        # 失败重试应当走新的审批，而不是拿旧批准再赌一次。
        self._interrupts.mark_resumed(approval_id)
        state = dict(plan.checkpoint.state)
        # 审批结论注入到保留键里：节点重跑时靠它判断「已批过了」。
        # 不直接合并 payload 到顶层，避免覆盖业务字段（如 payload 里恰好有同名字段）。
        state["__approval__"] = {
            "approval_id": plan.interrupt.approval_id,
            "status": plan.interrupt.status.value,
            "by": plan.interrupt.resolved_by,
            "reason": plan.interrupt.reason,
            **plan.payload,
        }
        self._emit(
            on_event,
            RESUME,
            {
                "approval_id": approval_id,
                "from_version": plan.checkpoint.version,
                "status": plan.interrupt.status.value,
                "node_id": plan.interrupt.node_id,
            },
        )
        return self.run(
            runtime=runtime,
            resume={
                "stack": [dict(frame) for frame in plan.checkpoint.stack],
                "state": state,
            },
            on_event=on_event,
        )

    # ------------------------------------------------------------ 取消
    def _cancel_probe(self, run_id: str) -> Callable[[], CancelRequest | None] | None:
        """给节点内协作点用的查询函数：**每次 check 都真的去 store 问一次**。

        不能传快照：节点开始之后到达的取消，快照里看不到，而那正是"点了取消还在跑"。
        """
        if self._control is None:
            return None
        return lambda: self._control.cancel_request(run_id)

    def _pending_cancel(
        self, run_id: str, deadline_at: float | None, deadline: float | None
    ) -> CancelRequest | None:
        """节点边界上的判定：有人要取消，或者 deadline 到了。

        没有 control store 就返回 ``None``——**不假装支持取消**。用同进程事件去实现的话，
        多副本部署下"界面已取消、另一个 worker 还在跑"是必然。
        """
        if self._control is None:
            return None
        request = self._control.cancel_request(run_id)
        if request is not None:
            return request
        if deadline_at is not None and time.perf_counter() > deadline_at:
            return self._control.request_cancel(
                run_id,
                reason=f"deadline {deadline}s 已到",
                requested_by="deadline",
            )
        return None

    def _cancelled(
        self,
        request: CancelRequest,
        *,
        work: State,
        trace: list[str],
        steps: int,
        started: float,
        stack: list[_Frame],
        on_event: EventSink | None,
        thread_id: str,
    ) -> RunResult:
        """把"停止"收敛成一次可解释的结束：状态落地 + 审计 + 事件 + 返回。

        返回的检查点是**最后一次真正落盘的那个**（不是内存里最新的）：取消之后若要
        恢复，应当从落盘点重跑，而不是从一个没被持久化过的中间态开始。
        """
        if self._control is not None:
            self._control.set_state(request.run_id, RunState.CANCELLED)
        self._write_cancel_audit(request)

        checkpoint = self._latest_checkpoint(stack, work, thread_id)
        self._emit(
            on_event,
            CANCEL,
            {
                "run_id": request.run_id,
                "reason": request.reason,
                "requested_by": request.requested_by,
                "step": steps,
            },
        )
        self._emit(
            on_event,
            RUN_END,
            {
                "status": "cancelled",
                "steps": steps,
                "elapsed": time.perf_counter() - started,
                "run_id": request.run_id,
                "reason": request.reason,
            },
        )
        return RunResult(
            status="cancelled",
            state=dict(work),
            path=tuple(trace),
            steps=steps,
            elapsed=time.perf_counter() - started,
            stack_depth=len(stack),
            cancel=request,
            _checkpoint=checkpoint,
        )

    def _latest_checkpoint(
        self, stack: list[_Frame], work: State, thread_id: str
    ) -> dict[str, Any]:
        """取最近一次落盘的检查点；还没有（或没配存储）就用当前内存快照。"""
        if self._checkpoints is not None:
            try:
                latest = self._checkpoints.latest(thread_id)
            except UnknownThreadError:
                return _checkpoint(stack, work)
            return {"stack": list(latest.stack), "state": dict(latest.state)}
        return _checkpoint(stack, work)

    def _write_cancel_audit(self, request: CancelRequest) -> None:
        """写一条 ``run.cancel``（Q-25 十个必发触发点之一）。

        审计失败**不影响取消**：日志告警即可。反过来的话，一个审计表写不进去就会让
        "用户点取消"这个动作失败，比漏记一条更糟。
        """
        if self._audit_sink is None:
            return
        try:
            self._audit_sink.write(
                AuditEvent(
                    action="run.cancel",
                    actor=Actor(subject_id=request.requested_by or "system", kind="system"),
                    resource=ResourceRef(type="run", id=request.run_id),
                    reason_code="cancelled",
                    extra={"reason": request.reason},
                )
            )
        except Exception as exc:  # noqa: BLE001 - 审计不能阻断取消
            _log.warning("写 run.cancel 审计失败（不影响取消）：%s: %s", type(exc).__name__, exc)

    def _persist(
        self,
        checkpoint: dict[str, Any],
        node_id: str,
        request: str,
        payload: Mapping[str, Any],
        *,
        version: int,
        thread_id: str,
    ) -> str | None:
        """中断时落库：一个检查点 + 一条待审批。没有配置存储就返回 ``None``。

        ``version`` 由调用方给：它已经推进过版本游标，这里再查一次 latest 会得到
        同一个值但多一次存储往返，更重要的是会让「事件里的版本」与「检查点版本」
        在并发场景下各自计算、可能不一致。
        """
        if self._checkpoints is None or self._interrupts is None:
            return None

        self._checkpoints.save(
            Checkpoint(
                thread_id=thread_id,
                version=version,
                stack=tuple(checkpoint["stack"]),
                state=dict(checkpoint["state"]),
            )
        )
        approval_id = new_approval_id()
        self._interrupts.create(
            PendingInterrupt(
                approval_id=approval_id,
                thread_id=thread_id,
                checkpoint_version=version,
                node_id=node_id,
                request=request,
                payload=dict(payload),
            )
        )
        return approval_id

    # ------------------------------------------------------------ 内部
    def _run_parallel(
        self,
        items: list[tuple[str, Mapping[str, Any]]],
        graph: GraphSpec,
        state: State,
        strategy: OnBranchError,
        path: tuple[str, ...],
        on_event: EventSink | None = None,
        *,
        max_steps: int | None = None,
    ) -> tuple[State, list[BranchError]]:
        """并发跑多个 (target, arg)。

        **失败策略的语义边界**：线程池无法中断已在跑的任务，所以 ``fail_fast``
        的真实行为是「不再等后续结果、把已提交的排队任务取消掉」，而不是「立刻
        停止全部」。文档必须这么写，否则就是承诺做不到的事。
        """
        if not items:
            return {}, []

        def run_one(item: tuple[str, Mapping[str, Any]]) -> tuple[Mapping[str, Any], bool]:
            """返回 ``(结果, 是否子图)``。

            子图分支返回的是**它自己已经归并好的最终状态**，外层不能再套一次
            reducer，否则会重复合并。这个差异用第二个返回值显式表达。
            """
            target, arg = item
            spec = self._specs[(graph.id, target)]
            local = dict(state)
            local.update(arg)

            # 并发分支不走主循环，必须自己埋点。否则 node_start/node_end 只覆盖串行
            # 路径，而并发段恰恰是最需要观察的地方——它会变成黑盒。
            # 分支事件带 branch=True 且不含 checkpoint_version：分支不是独立的
            # 恢复单元，恢复点由主循环在节点边界建立。
            self._emit(
                on_event,
                NODE_START,
                {
                    "node_id": target,
                    "node_type": spec.type,
                    "graph_id": graph.id,
                    "branch": True,
                },
            )

            try:
                if spec.type in self._subgraphs:
                    sub = self._subgraphs[spec.type]
                    sub_engine = Engine(
                        sub,
                        self._nodes,
                        self._routers,
                        subgraphs=self._subgraphs,
                        reducers=self._reducers,
                        max_steps=max_steps if max_steps is not None else self._max_steps,
                        loop_window=self._loop_window,
                    )
                    result = sub_engine.run(local)
                    if result.status == "interrupted":
                        raise EngineError(
                            f"并行分支 {target!r} 内的子图在节点 "
                            f"{result.interrupt.node_id if result.interrupt else '?'} 中断："
                            "P2 不支持并行分支内的中断（多分支各自的中断点无法收敛成一个恢复点）"
                        )
                    self._emit(
                        on_event,
                        NODE_END,
                        {"node_id": target, "branch": True, "entered_subgraph": sub.id},
                    )
                    return result.state, True

                impl = self._nodes.resolve(spec.type)
                out = impl(spec.config, local)
            except Exception as exc:  # noqa: BLE001 - 记录后原样抛出，语义不变
                self._emit(
                    on_event,
                    NODE_ERROR,
                    {
                        "node_id": target,
                        "branch": True,
                        "error_type": type(exc).__name__,
                        "message": str(exc),
                    },
                )
                raise

            self._emit(
                on_event,
                NODE_END,
                {
                    "node_id": target,
                    "branch": True,
                    "changed_keys": sorted(out.keys()) if isinstance(out, Mapping) else [],
                },
            )
            return (out if isinstance(out, Mapping) else {}), False

        merged: State = {}
        errors: list[BranchError] = []
        with ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(items))) as pool:
            submitted = [
                (target, arg, pool.submit(run_one, (target, arg))) for target, arg in items
            ]
            for index, (target, _arg, future) in enumerate(submitted):
                try:
                    out = future.result()
                except Exception as exc:  # noqa: BLE001 - 按策略处理
                    wrapped = NodeExecutionError(target, path, exc, branch=target)
                    if strategy == "fail_fast":
                        for _t, _a, later in submitted[index + 1 :]:
                            later.cancel()  # 只能取消还没开始的
                        raise wrapped from exc
                    errors.append(BranchError(branch=target, error=wrapped))
                    continue
                payload, from_subgraph = out
                if from_subgraph:
                    merged.update(payload)  # 子图已自行归并，这里只覆盖
                else:
                    for key, value in payload.items():
                        self._merge_value(merged, key, value, state)

        if errors and strategy == "collect":
            raise _aggregate(errors)
        return merged, errors

    def _merge_value(self, merged: State, key: str, value: Any, base: State) -> None:
        # 合并语义在 ``agentkit.state``：并行分支、中断恢复与检查点回放必须用同一套，
        # 否则「先写分支」与「后写分支」会给出不同结果，且只在特定分支顺序下暴露。
        merge_value(merged, key, value, base, self._reducers.get(key))

    def _route(
        self,
        graph: GraphSpec,
        spec: NodeSpec,
        state: State,
        *,
        exclude: frozenset[str] = frozenset(),
    ) -> str | None:
        default: str | None = None
        edges = self._edges.get((graph.id, spec.id), ())
        for edge in edges:
            if edge.target in exclude:
                continue
            if edge.router is None:
                default = edge.target
                continue
            fn = self._routers.resolve(edge.router)
            if fn(state, spec.config):
                return edge.target
        if default is None:
            remaining = [e for e in edges if e.target not in exclude]
            if remaining:
                raise NoRouteError(spec.id, tuple(state))
        return default

    def _pop_level(self, stack: list[_Frame], work: State) -> str | None:
        stack.pop()
        while stack:
            parent = stack[-1]
            spec = self._specs[(parent.graph.id, parent.node_id)]
            nxt = self._route(parent.graph, spec, work)
            if nxt is not None:
                return nxt
            stack.pop()
        return None


# ---------------------------------------------------------------- 辅助
def _parallel_items(
    out: FanOut | SendBatch,
) -> tuple[list[tuple[str, Mapping[str, Any]]], OnBranchError]:
    if isinstance(out, FanOut):
        return [(target, {}) for target in out.targets], out.on_branch_error
    return [(send.target, dict(send.arg)) for send in out.sends], out.on_branch_error


def _aggregate(errors: list[BranchError]) -> EngineError:
    detail = "；".join(f"分支 {e.branch!r}: {e.error.cause}" for e in errors)
    return EngineError(f"并发分支失败（共 {len(errors)} 个）：{detail}")


def _checkpoint(stack: list[_Frame], work: State) -> dict[str, Any]:
    return {
        "stack": [
            {"graph_id": f.graph.id, "node_id": f.node_id, "path": list(f.path)} for f in stack
        ],
        "state": dict(work),
    }


def _fingerprint(state: State) -> str:
    """状态指纹。算法在 ``agentkit.state``：检查点比对与重放一致性必须同一个算法。"""
    return fingerprint(state)
