"""图执行器：栈式主循环 + 线程池并行 + 可恢复中断。

与 spike 版本的关键差别（都是 spike 得出的结论）：

1. 实现按 **type** 取自 :class:`NodeRegistry`，不是按 node id
2. 路由走 :class:`RouterRegistry` 里注册的函数，**不求值任何字符串**
3. 中断用**执行栈**做 checkpoint，恢复只重跑栈顶节点
4. 并发分支有 ``on_branch_error`` 三策略，且错误一定带分支标识

刻意不做：持久化、流式、节点级超时——这些属于 T16/T17 与工程件。
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Mapping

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
    FANOUT,
    INTERRUPT,
    NODE_END,
    NODE_ERROR,
    NODE_START,
    RESUME,
    RUN_END,
    RUN_START,
    EventSink,
)
from .registry import NodeRegistry, RouterRegistry

__all__ = ("Engine", "RunResult", "InterruptInfo", "BranchError", "Reducer")

State = dict[str, Any]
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

    status: Literal["done", "interrupted", "done_with_errors"]
    state: State
    path: tuple[str, ...]
    steps: int
    elapsed: float = 0.0
    stack_depth: int = 1
    interrupt: InterruptInfo | None = None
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

    def _current_version(self) -> int:
        """本线程当前的最新检查点版本；没有存储或没有历史时返回 0。"""
        if self._checkpoints is None:
            return 0
        try:
            return self._checkpoints.latest(self._thread_id).version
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
                    thread_id=self._thread_id,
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
        resume: Mapping[str, Any] | None = None,
        on_event: EventSink | None = None,
    ) -> RunResult:
        started = time.perf_counter()
        steps = 0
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
        version_cursor = self._current_version()

        self._emit(
            on_event,
            RUN_START,
            {
                "graph_id": self._graph.id,
                "thread_id": self._thread_id,
                "entry": self._graph.entry,
                "resumed": resume is not None,
                "stack_depth": len(stack),
            },
        )

        while True:
            frame = stack[-1]
            if steps >= self._max_steps:
                raise LoopDetectedError(
                    frame.node_id, tuple(trace), f"超过步数预算 {self._max_steps}"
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
            try:
                out = impl(spec.config, work)
            except NodeInterrupt as signal:
                version_cursor += 1
                checkpoint = _checkpoint(stack, work)
                approval_id = self._persist(
                    checkpoint,
                    frame.node_id,
                    signal.request,
                    signal.payload,
                    version=version_cursor,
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
                    items, frame.graph, work, strategy, tuple(trace), on_event
                )
                work.update(delta)
                branch_errors.extend(errors)
                nxt = self._route(frame.graph, spec, work, exclude=frozenset(t for t, _ in items))
            elif isinstance(out, Command):
                work.update(out.update)
                nxt = out.goto
            else:
                if isinstance(out, Mapping):
                    work.update(out)
                nxt = self._route(frame.graph, spec, work)

            if nxt is not None:
                frame.node_id = nxt
                continue

            follow = self._pop_level(stack, work)
            if follow is None:
                status = "done_with_errors" if branch_errors else "done"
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
        on_event: EventSink | None = None,
        allow_rejected: bool = False,
    ) -> RunResult:
        """按审批 ID 恢复执行。

        顺序固定：查审批 → **fencing 校验**（该检查点必须仍是最新版本）→ 加载 →
        从栈顶重跑。任何一步不满足都报错，不自动挑「最接近」的版本。
        """
        if self._checkpoints is None or self._interrupts is None:
            raise EngineError("没有配置 checkpoint/interrupt 存储，无法按审批 ID 恢复")
        allowed: tuple[InterruptStatus, ...] = (
            (InterruptStatus.APPROVED, InterruptStatus.REJECTED)
            if allow_rejected
            else (InterruptStatus.APPROVED,)
        )
        plan = plan_resume(self._checkpoints, self._interrupts, approval_id, allowed=allowed)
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
            resume={
                "stack": [dict(frame) for frame in plan.checkpoint.stack],
                "state": state,
            },
            on_event=on_event,
        )

    def _persist(
        self,
        checkpoint: dict[str, Any],
        node_id: str,
        request: str,
        payload: Mapping[str, Any],
        *,
        version: int,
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
                thread_id=self._thread_id,
                version=version,
                stack=tuple(checkpoint["stack"]),
                state=dict(checkpoint["state"]),
            )
        )
        approval_id = new_approval_id()
        self._interrupts.create(
            PendingInterrupt(
                approval_id=approval_id,
                thread_id=self._thread_id,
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
                        max_steps=self._max_steps,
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
        reducer = self._reducers.get(key)
        if key in merged:
            merged[key] = reducer(merged[key], value) if reducer else value
        elif reducer is not None and key in base:
            merged[key] = reducer(base[key], value)
        else:
            merged[key] = value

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
    try:
        raw = json.dumps(state, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        raw = repr(sorted(state.items(), key=lambda kv: kv[0]))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
