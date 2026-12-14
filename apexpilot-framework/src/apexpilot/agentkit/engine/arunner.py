"""异步执行器：给异步节点用的 ``Engine``。

## 为什么需要它

``Engine.run`` 是同步的，节点以 ``impl(spec.config, work)`` **同步调用**。宿主如果
跑在事件循环里（FastAPI、aiohttp），节点必然是 ``async def``——它要 await 模型、
await 工具、await 数据库。把 async 节点塞进同步引擎，节点返回的是 coroutine 对象，
引擎把它当普通返回值塞进状态，现象是状态里躺着 ``<coroutine object>`` 外加一条
``RuntimeWarning: coroutine ... was never awaited``。

宿主侧没有干净的绕法：在节点里 ``asyncio.run()`` 会报
``asyncio.run() cannot be called from a running event loop``。

## 与同步引擎的关系

**只覆盖 ``run`` 与检查点读写**。状态归并、路由、环检测、取消、审计这些逻辑与
「怎么调节点」无关，全部复用父类实现——两份实现会漂移，而漂移只在特定图结构下
暴露（参见 ``Engine.run`` 里那段关于串行覆盖与并行 reducer 的注释）。

检查点不能复用：父类拿的是同步存储（``RelationalStore`` 直接返回行数），异步宿主
用它就是在事件循环里做同步 IO。本类改走 ``AsyncCheckpointStore``，并在构造期校验
传入的确实是异步实现——同步版的方法名与异步版完全一样，只能看是不是协程函数。

## 并行分支

``FanOut`` / ``SendBatch`` 用 ``asyncio.gather`` 并发跑：节点分支直接 await，子图
分支（同步 ``Engine``）放进线程跑，避免在事件循环里阻塞。失败策略与同步版本同义：
``fail_fast`` 在第一个分支出错时抛错、其余分支不再等待；``collect`` 收齐全部错误后
汇总抛出。
"""

from __future__ import annotations

import asyncio
import inspect
import time
from typing import Any, Mapping

from apexpilot.agentkit.checkpoint import (
    Checkpoint,
    PendingInterrupt,
    UnknownThreadError,
    new_approval_id,
)
from apexpilot.agentkit.engine.errors import EngineError, LoopDetectedError, NodeExecutionError
from apexpilot.agentkit.engine.errors import NodeExecutionError as _NodeExecutionError  # noqa: F401
from apexpilot.agentkit.engine.events import (
    FANOUT,
    INTERRUPT,
    NODE_END,
    NODE_ERROR,
    NODE_START,
    RUN_END,
    RUN_START,
    event_scope,
)
from apexpilot.agentkit.engine.runcontrol import RunState, reset_cancel_scope, set_cancel_scope
from apexpilot.agentkit.engine.runner import (
    BranchError,
    Command,
    Engine,
    EventSink,
    FanOut,
    InterruptInfo,
    NodeInterrupt,
    RunCancelled,
    RunResult,
    SendBatch,
    State,
    _aggregate,
    _checkpoint,
    _fingerprint,
    _Frame,
    _parallel_items,
)
from apexpilot.agentkit.engine.runtime import runtime_scope

__all__ = ("AsyncEngine",)


class AsyncEngine(Engine):
    """与 :class:`Engine` 等价，但 ``arun`` 是协程、节点以 ``await`` 调用。

    节点可以是 ``async def`` 也可以是普通函数——``await`` 前先判断返回值是否
    awaitable。这不是配置开关：同步/异步是节点实现的事实，调用方无法预先声明。
    """

    def __init__(
        self,
        graph: Any,
        nodes: Any,
        routers: Any,
        *,
        checkpoints: Any = None,
        interrupts: Any = None,
        **kwargs: Any,
    ) -> None:
        _require_async_store(checkpoints, name="checkpoints", method="save")
        _require_async_store(interrupts, name="interrupts", method="create")
        super().__init__(
            graph,
            nodes,
            routers,
            checkpoints=checkpoints,
            interrupts=interrupts,
            **kwargs,
        )

    async def _acurrent_version(self, thread_id: str) -> int:
        """本线程当前最新的检查点版本；没有存储或没有历史时返回 0。"""
        if self._checkpoints is None:
            return 0
        try:
            return (await self._checkpoints.latest(thread_id)).version
        except UnknownThreadError:
            return 0

    async def _acommit_node(
        self,
        sink: EventSink | None,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        snapshot: Mapping[str, Any] | None,
        version: int,
        thread_id: str,
    ) -> int:
        """提交一条节点事件：有 sink 交给它原子落库，没有就自己写异步存储。"""
        if sink is not None:
            return self._emit(sink, event_type, payload, snapshot)
        if snapshot is not None and self._checkpoints is not None:
            await self._checkpoints.save(
                Checkpoint(
                    thread_id=thread_id,
                    version=version,
                    stack=tuple(snapshot["stack"]),
                    state=dict(snapshot["state"]),
                )
            )
        return -1

    async def _apersist(
        self,
        checkpoint: dict[str, Any],
        node_id: str,
        request: str,
        payload: Mapping[str, Any],
        *,
        version: int,
        thread_id: str,
    ) -> str | None:
        """中断时落库（协程版）：一个检查点 + 一条待审批。

        同步版 ``_persist`` 调的是 ``self._checkpoints.save(...)``；异步存储的 ``save``
        返回协程，不 ``await`` 就永远不落盘（只留一条 RuntimeWarning），于是「审批挂起了、
        恢复时找不到检查点」。所以协程执行器必须走这个版本，不能复用同步那个。
        """
        if self._checkpoints is None or self._interrupts is None:
            return None

        await self._checkpoints.save(
            Checkpoint(
                thread_id=thread_id,
                version=version,
                stack=tuple(checkpoint["stack"]),
                state=dict(checkpoint["state"]),
            )
        )
        approval_id = new_approval_id()
        await self._interrupts.create(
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

    async def arun(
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
        """跑一次（协程版）。参数语义与 :meth:`Engine.run` 完全一致。

        ``on_event`` 与 ``runtime`` 在这里都进上下文：节点里 ``emit()`` 发业务事件、
        ``runtime_get()`` 取外部依赖，都不必自己持有。同步版由 ``run`` 建立作用域，
        协程版必须自己建——漏了的表现是「异步宿主里业务事件全丢、runtime 全空」，
        而且不报错。

        ``max_steps`` 是本次运行的步数预算覆盖值，口径与同步版相同：只作用于这一次，
        不落回 ``self``。
        """
        if max_steps is not None and max_steps < 1:
            raise ValueError(f"max_steps 至少为 1，当前为 {max_steps!r}")
        with event_scope(on_event), runtime_scope(runtime):
            return await self._arun(
                state,
                resume=resume,
                on_event=on_event,
                run_id=run_id,
                deadline=deadline,
                thread_id=thread_id,
                max_steps=max_steps,
            )

    async def _arun(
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
        # 线程号逐次解析（构造期值只是默认），与同步版语义一致。
        resolved_thread_id = str(thread_id or self._thread_id)
        resolved_run_id = str(run_id or resolved_thread_id)
        deadline_at = time.perf_counter() + deadline if deadline is not None else None
        if self._control is not None:
            self._control.set_state(resolved_run_id, RunState.RUNNING)
        steps = 0
        # 步数预算：本次传入的覆盖值优先，否则用构造期默认。
        # 覆盖值来自宿主（用户可在设置里配自己的上限）；引擎实例是所有会话共享的，
        # 所以预算不能写到 self 上——那样并发会话盯的会是同一个计数器。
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
        version_cursor = await self._acurrent_version(resolved_thread_id)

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
            start_snapshot = _checkpoint(stack, work) if self._node_checkpoints else None
            if start_snapshot is not None:
                version_cursor += 1
            await self._acommit_node(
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
            scope = set_cancel_scope(self._cancel_probe(resolved_run_id))
            try:
                out = impl(spec.config, work)
                # 节点是同步函数时没有 await；是协程时等它跑完。判断放在这里而不是
                # 构造期——节点实现是注册期才确定的，调用方无法提前声明。
                if inspect.isawaitable(out):
                    out = await out
            except RunCancelled as signal:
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
                approval_id = await self._apersist(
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
                reset_cancel_scope(scope)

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
                delta, errors = await _arun_parallel(
                    self, items, frame.graph, work, strategy, tuple(trace), on_event,
                    max_steps=budget,
                )
                work.update(delta)
                branch_errors.extend(errors)
                nxt = self._route(
                    frame.graph, spec, work, exclude=frozenset(t for t, _ in items)
                )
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


def _require_async_store(store: Any, *, name: str, method: str) -> None:
    """确认宿主传进来的是异步存储。

    同步 store 与异步 store 的方法名完全一致（``save`` / ``load`` / ``latest``），
    ``isinstance`` 的协议检查区分不出来，只能看那个方法是不是协程函数。构造期报错，
    避免运行到第一个节点才发现「await 了一个 None」。
    """
    if store is None:
        return
    fn = getattr(store, method, None)
    if fn is None:
        raise EngineError(
            f"{name} 缺少 {method}() 方法，不满足 AsyncCheckpointStore / AsyncInterruptStore 协议"
        )
    if not inspect.iscoroutinefunction(fn):
        raise EngineError(
            f"{name} 必须是异步实现（AsyncCheckpointStore / AsyncInterruptStore），"
            f"收到的是同步 store：{type(store).__name__}.{method} 不是协程"
        )


async def _arun_parallel(
    engine: "AsyncEngine",
    items: list[tuple[str, Mapping[str, Any]]],
    graph: Any,
    state: State,
    strategy: str,
    path: tuple[str, ...],
    on_event: EventSink | None = None,
    *,
    max_steps: int | None = None,
) -> tuple[State, list[BranchError]]:
    """并发跑多个 ``(target, arg)``。

    与同步版 ``Engine._run_parallel`` 同义，区别只在调度：异步节点直接 ``await``，
    子图分支是同步 ``Engine``，用 ``asyncio.to_thread`` 放进线程跑，避免阻塞事件循环。
    失败策略：``fail_fast`` 首个分支出错即抛；``collect`` 收齐后由 ``_aggregate`` 汇总。
    """
    if not items:
        return {}, []

    async def run_one(item: tuple[str, Mapping[str, Any]]) -> tuple[Mapping[str, Any], bool]:
        target, arg = item
        spec = engine._specs[(graph.id, target)]
        local = dict(state)
        local.update(arg)

        engine._emit(
            on_event,
            NODE_START,
            {"node_id": target, "node_type": spec.type, "graph_id": graph.id, "branch": True},
        )
        try:
            if spec.type in engine._subgraphs:
                sub = engine._subgraphs[spec.type]
                sub_engine = Engine(
                    sub,
                    engine._nodes,
                    engine._routers,
                    subgraphs=engine._subgraphs,
                    reducers=engine._reducers,
                    max_steps=max_steps if max_steps is not None else engine._max_steps,
                    loop_window=engine._loop_window,
                )
                result = await asyncio.to_thread(sub_engine.run, local)
                if result.status == "interrupted":
                    raise EngineError(
                        f"并行分支 {target!r} 内的子图在节点 "
                        f"{result.interrupt.node_id if result.interrupt else '?'} 中断："
                        "多分支各自的中断点无法收敛成一个恢复点"
                    )
                engine._emit(
                    on_event,
                    NODE_END,
                    {"node_id": target, "branch": True, "entered_subgraph": sub.id},
                )
                return result.state, True

            impl = engine._nodes.resolve(spec.type)
            out = impl(spec.config, local)
            if inspect.isawaitable(out):
                out = await out
        except Exception as exc:  # noqa: BLE001 - 记录后原样抛出，语义不变
            engine._emit(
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

        engine._emit(
            on_event,
            NODE_END,
            {
                "node_id": target,
                "branch": True,
                "changed_keys": sorted(out.keys()) if isinstance(out, Mapping) else [],
            },
        )
        return (out if isinstance(out, Mapping) else {}), False

    def merge(merged: State, payload: Mapping[str, Any], from_subgraph: bool) -> None:
        if from_subgraph:
            merged.update(payload)  # 子图已自行归并，这里只覆盖
            return
        for key, value in payload.items():
            engine._merge_value(merged, key, value, state)

    merged: State = {}
    errors: list[BranchError] = []

    if strategy == "fail_fast":
        results = await asyncio.gather(*(run_one(item) for item in items))
        for payload, from_subgraph in results:
            merge(merged, payload, from_subgraph)
        return merged, errors

    outcomes = await asyncio.gather(*(run_one(item) for item in items), return_exceptions=True)
    for (target, _arg), outcome in zip(items, outcomes):
        if isinstance(outcome, BaseException):
            errors.append(
                BranchError(
                    branch=target,
                    error=NodeExecutionError(target, path, outcome, branch=target),
                )
            )
            continue
        payload, from_subgraph = outcome
        merge(merged, payload, from_subgraph)

    if errors:
        raise _aggregate(errors)
    return merged, errors
