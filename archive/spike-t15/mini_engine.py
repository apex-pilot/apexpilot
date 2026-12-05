"""T15 spike —— 最小图执行器。

**性质**：验证脚本，不进 ``src/``、不参与打包、不承诺 API 稳定。
**目的**：回答「零第三方依赖自研图执行器，复杂语义是否跑得通」。

被验证的语义：

1. 条件路由（branch）
2. ``interrupt`` + 跨进程恢复（状态逐字段一致）
3. 并发分支 fan-out / fan-in（真并行 + 确定性归并）
4. ``Command`` 显式跳转 + 环检出
5. 错误传播（带节点与路径）
6. **嵌套 ``interrupt``**：子图内中断、父图恢复（spike-2）
7. **``Send`` 动态扇出**：分支数量运行时决定（spike-2）
8. **状态 reducer**：多分支写同一 key 的合并策略（spike-2）

刻意不做的：持久化、流式、重试、节点级超时——spike 只验语义，不验工程完备性。
"""

from __future__ import annotations

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from apexpilot.kernel.graph import EdgeSpec, GraphSpec, GraphValidator, NodeSpec

State = dict[str, Any]
NodeFn = Callable[[State], Any]
Reducer = Callable[[Any, Any], Any]

#: 条件表达式求值的白名单命名空间。**这是隐藏成本点**：生产实现必须换成
#: 注册函数引用（见裁决 `docs/实施/裁决-Q09.md` §5.2），否则是注入漏洞。
_EVAL_GLOBALS: dict[str, Any] = {
    "__builtins__": {},
    "len": len,
    "abs": abs,
    "min": min,
    "max": max,
    "int": int,
    "str": str,
    "bool": bool,
    "float": float,
}


# ---------------------------------------------------------------- 控制信号
class NodeInterrupt(Exception):
    """节点主动暂停，等待外部输入（审批 / 补参数）。

    恢复语义：**节点会被从头重新执行**（与 LangGraph 一致）。这意味着节点在
    ``raise NodeInterrupt`` 之前的部分必须可重放——这是对节点作者的真实约束。
    """

    def __init__(self, request: str, payload: Mapping[str, Any] | None = None) -> None:
        super().__init__(request)
        self.request = request
        self.payload = dict(payload or {})


@dataclass(frozen=True)
class Command:
    """显式跳转：跳过出边，直接去指定节点。"""

    goto: str
    update: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FanOut:
    """静态并行分支：目标在**定义期**就固定。"""

    targets: tuple[str, ...]


@dataclass(frozen=True)
class Send:
    """动态分支的一条：用 ``arg`` 覆盖/补充状态后执行 ``target``。"""

    target: str
    arg: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SendBatch:
    """动态扇出：分支数量在**运行期**决定（如「每个待办各开一个分支」）。"""

    sends: tuple[Send, ...]


# ---------------------------------------------------------------- 错误
class GraphRunError(Exception):
    """执行期错误基类：一律携带节点与路径，便于对着配置定位。"""


class NodeExecutionError(GraphRunError):
    def __init__(self, node_id: str, path: list[str], cause: BaseException) -> None:
        super().__init__(
            f"节点 {node_id!r} 执行失败（路径 {' → '.join(path)}）：{type(cause).__name__}: {cause}"
        )
        self.node_id = node_id
        self.path = tuple(path)
        self.cause = cause


class NoRouteError(GraphRunError):
    def __init__(self, node_id: str, state: State) -> None:
        super().__init__(
            f"节点 {node_id!r} 没有可走的出边（state 键：{sorted(state)}）——"
            "条件边全部为假且没有无条件兜底边"
        )


class LoopDetectedError(GraphRunError):
    def __init__(self, node_id: str, path: list[str], reason: str) -> None:
        super().__init__(f"节点 {node_id!r} 触发环检测（{' → '.join(path[-6:])}）：{reason}")


# ---------------------------------------------------------------- 结果与检查点
@dataclass(frozen=True)
class InterruptInfo:
    node_id: str
    request: str
    payload: dict[str, Any]
    path: tuple[str, ...]
    stack_depth: int = 1


@dataclass
class RunResult:
    status: str  # "done" | "interrupted"
    state: State
    path: tuple[str, ...]
    steps: int
    interrupt: InterruptInfo | None = None
    elapsed: float = 0.0
    stack_depth: int = 1
    _checkpoint: dict[str, Any] = field(default_factory=dict, repr=False)

    def checkpoint(self) -> dict[str, Any]:
        """可 JSON 序列化的检查点：模拟「存库 → 新进程恢复」。"""
        return self._checkpoint


@dataclass
class _Frame:
    """执行栈的一层：某个图里停在哪、走过哪些节点。"""

    graph: GraphSpec
    node_id: str
    path: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- 执行器
class MiniEngine:
    """最小执行器：栈式主循环 + 线程池做并行分支。"""

    def __init__(
        self,
        spec: GraphSpec,
        nodes: Mapping[str, NodeFn],
        *,
        subgraphs: Mapping[str, GraphSpec] | None = None,
        reducers: Mapping[str, Reducer] | None = None,
        max_steps: int = 100,
        loop_window: int = 3,
    ) -> None:
        GraphValidator().validate(spec)
        self._spec = spec
        self._subgraphs = dict(subgraphs or {})
        self._reducers = dict(reducers or {})
        self._max_steps = max_steps
        self._loop_window = loop_window

        # graph_id → spec（恢复时按 id 找回图定义）
        self._graph_by_id: dict[str, GraphSpec] = {spec.id: spec}
        for sub in self._subgraphs.values():
            GraphValidator().validate(sub)
            self._graph_by_id[sub.id] = sub

        # (graph_id, node_id) → node type，避免反复线性查
        self._types: dict[tuple[str, str], str] = {}
        for graph in self._graph_by_id.values():
            for node in graph.nodes:
                self._types[(graph.id, node.id)] = node.type

        # 实现覆盖：所有图里出现的 type 都必须有实现，且不能有多余实现
        used = set(self._types.values())
        # 子图类型由 subgraphs 提供，不需要实现函数
        missing = used - set(nodes) - set(self._subgraphs)
        extra = set(nodes) - used - set(self._subgraphs)
        if missing:
            raise GraphRunError(f"以下节点类型没有实现：{sorted(missing)}")
        if extra:
            raise GraphRunError(f"以下实现没有对应节点：{sorted(extra)}")
        self._nodes = dict(nodes)

        # type → 出边列表（按图分组）
        self._edges: dict[tuple[str, str], list[EdgeSpec]] = {}
        for graph in self._graph_by_id.values():
            for edge in graph.edges:
                self._edges.setdefault((graph.id, edge.source), []).append(edge)

    # ------------------------------------------------------------ 公开入口
    def run(
        self,
        state: State | None = None,
        *,
        resume: Mapping[str, Any] | None = None,
    ) -> RunResult:
        started = time.perf_counter()
        steps = 0
        seen: dict[tuple[str, str], list[str]] = {}

        if resume is None:
            stack = [_Frame(self._spec, self._spec.entry, [])]
            work = dict(state or {})
        else:
            stack = [
                _Frame(self._graph_by_id[raw["graph_id"]], raw["node_id"], list(raw["path"]))
                for raw in resume["stack"]
            ]
            top = stack[-1]
            if top.path and top.path[-1] == top.node_id:
                top.path.pop()  # 被打断的节点会重跑
            work = dict(resume["state"])

        while True:
            frame = stack[-1]
            if steps >= self._max_steps:
                raise LoopDetectedError(
                    frame.node_id, frame.path, f"超过步数预算 {self._max_steps}"
                )
            steps += 1
            frame.path.append(frame.node_id)

            # 环检测：同一图同一节点 + 同一状态指纹重复 ⇒ 死循环
            key = (frame.graph.id, frame.node_id)
            fingerprint = self._fingerprint(work)
            history = seen.setdefault(key, [])
            if fingerprint in history:
                raise LoopDetectedError(
                    frame.node_id, frame.path, f"状态指纹 {fingerprint[:8]} 重复出现（无状态推进）"
                )
            history.append(fingerprint)
            if len(history) > self._loop_window:
                history.pop(0)

            node_type = self._types[(frame.graph.id, frame.node_id)]

            # 子图：压栈，进入子图入口
            if node_type in self._subgraphs:
                sub = self._subgraphs[node_type]
                stack.append(_Frame(sub, sub.entry, []))
                continue

            try:
                out = self._nodes[node_type](work)
            except NodeInterrupt as signal:
                return RunResult(
                    status="interrupted",
                    state=dict(work),
                    path=tuple(frame.path),
                    steps=steps,
                    interrupt=InterruptInfo(
                        node_id=frame.node_id,
                        request=signal.request,
                        payload=signal.payload,
                        path=tuple(frame.path),
                        stack_depth=len(stack),
                    ),
                    elapsed=time.perf_counter() - started,
                    stack_depth=len(stack),
                    _checkpoint=self._build_checkpoint(stack, work),
                )
            except Exception as exc:  # noqa: BLE001 - 统一包装成可定位错误
                raise NodeExecutionError(frame.node_id, frame.path, exc) from exc

            # 静态并行分支
            if isinstance(out, FanOut):
                work.update(self._run_parallel([(t, {}) for t in out.targets], frame.graph, work))
                nxt = self._route(frame.graph, frame.node_id, work, exclude=frozenset(out.targets))
            # 动态扇出
            elif isinstance(out, SendBatch):
                items = [(s.target, dict(s.arg)) for s in out.sends]
                work.update(self._run_parallel(items, frame.graph, work))
                # 与 FanOut 同理：被 Send 到的节点是执行体，不是路由目标
                nxt = self._route(
                    frame.graph, frame.node_id, work, exclude=frozenset(s.target for s in out.sends)
                )
            # 显式跳转
            elif isinstance(out, Command):
                work.update(out.update)
                nxt = out.goto
            else:
                if isinstance(out, Mapping):
                    work.update(out)
                nxt = self._route(frame.graph, frame.node_id, work)

            if nxt is not None:
                frame.node_id = nxt
                continue

            # 当前层结束：弹栈并让父图沿子图节点的出边继续
            follow = self._pop_level(stack, work)
            if follow is None:
                return RunResult(
                    status="done",
                    state=dict(work),
                    path=tuple(frame.path),
                    steps=steps,
                    elapsed=time.perf_counter() - started,
                    stack_depth=1,
                )
            stack[-1].node_id = follow

    # ------------------------------------------------------------ 内部
    def _pop_level(self, stack: list[_Frame], work: State) -> str | None:
        """弹出一层；返回父图要去的下一个节点，全空则返回 ``None``。"""
        stack.pop()
        while stack:
            parent = stack[-1]
            nxt = self._route(parent.graph, parent.node_id, work)
            if nxt is not None:
                return nxt
            stack.pop()
        return None

    def _route(
        self, graph: GraphSpec, node_id: str, state: State, *, exclude: frozenset[str] = frozenset()
    ) -> str | None:
        """按出边条件路由；无条件边兜底；都没有则视为本层终点。"""
        default: str | None = None
        edges = self._edges.get((graph.id, node_id), ())
        for edge in edges:
            if edge.target in exclude:
                continue
            if not edge.router:
                default = edge.target
                continue
            if self._eval(edge.router, state):
                return edge.target
        if default is None:
            remaining = [e for e in edges if e.target not in exclude]
            if remaining:
                raise NoRouteError(node_id, state)
        return default

    @staticmethod
    def _eval(condition: str, state: State) -> bool:
        try:
            return bool(eval(condition, dict(_EVAL_GLOBALS), dict(state)))  # noqa: S307
        except Exception as exc:  # noqa: BLE001 - 条件写错要报成可定位错误
            raise GraphRunError(f"条件表达式 {condition!r} 求值失败：{exc}") from exc

    def _run_parallel(
        self, items: list[tuple[str, Mapping[str, Any]]], graph: GraphSpec, state: State
    ) -> State:
        """并发跑多个 (target, arg)，各自在 state 副本上执行，按声明顺序归并。

        返回值是「要合并进主状态的部分」：有 reducer 的 key 会与旧值合并，
        没有的按声明顺序后者覆盖前者。
        """
        if not items:
            return {}

        def run_one(item: tuple[str, Mapping[str, Any]]) -> Mapping[str, Any]:
            target, arg = item
            local = dict(state)
            local.update(arg)
            out = self._nodes[self._types[(graph.id, target)]](local)
            return out if isinstance(out, Mapping) else {}

        with ThreadPoolExecutor(max_workers=min(8, len(items))) as pool:
            outs = list(pool.map(run_one, items))

        merged: State = {}
        for out in outs:  # 按声明顺序，不受线程完成顺序影响
            for key, value in out.items():
                self._merge_value(merged, key, value, state)
        return merged

    def _merge_value(self, merged: State, key: str, value: Any, base_state: State) -> None:
        reducer = self._reducers.get(key)
        if key in merged:
            merged[key] = reducer(merged[key], value) if reducer else value
        elif reducer is not None and key in base_state:
            merged[key] = reducer(base_state[key], value)
        else:
            merged[key] = value

    @staticmethod
    def _build_checkpoint(stack: list[_Frame], work: State) -> dict[str, Any]:
        return {
            "stack": [
                {"graph_id": f.graph.id, "node_id": f.node_id, "path": list(f.path)} for f in stack
            ],
            "state": dict(work),
        }

    @staticmethod
    def _fingerprint(state: State) -> str:
        try:
            raw = json.dumps(state, sort_keys=True, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            raw = repr(sorted(state.items(), key=lambda kv: kv[0]))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


__all__ = (
    "MiniEngine",
    "Command",
    "FanOut",
    "Send",
    "SendBatch",
    "NodeInterrupt",
    "RunResult",
    "InterruptInfo",
    "GraphRunError",
    "NodeExecutionError",
    "NoRouteError",
    "LoopDetectedError",
    "NodeSpec",
    "EdgeSpec",
    "GraphSpec",
)
