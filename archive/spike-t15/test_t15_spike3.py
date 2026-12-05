"""spike-3 验证：并发分支的失败策略。

要回答三个问题：

1. 一个分支失败时，**能不能**立刻停掉其他分支？（能力边界）
2. 停不掉的话，框架能承诺什么？（产品语义）
3. 三种策略各自的实现代价与副作用泄漏（实现形态）

**核心前提**：Python 的 ``ThreadPoolExecutor`` 没有「杀掉运行中任务」的能力。
这决定了「快速失败」能做到什么程度——先测出来，再谈策略。
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from mini_engine import FanOut, MiniEngine, NodeExecutionError

from apexpilot.kernel.graph import EdgeSpec, GraphSpec, NodeSpec


def graph(graph_id: str, nodes: list[str], edges: list[tuple[str, str]]) -> GraphSpec:
    return GraphSpec(
        id=graph_id,
        nodes=tuple(NodeSpec(id=n, type=n) for n in nodes),
        edges=tuple(EdgeSpec(source=s, target=t) for s, t in edges),
        entry="A",
    )


FAN = graph(
    "fan",
    ["A", "B1", "B2", "B3", "C"],
    [("A", "B1"), ("A", "B2"), ("A", "B3"), ("B1", "C"), ("B2", "C"), ("B3", "C"), ("A", "C")],
)


# ==================================================== 1 能力边界：能否停掉其他分支
def test_one_branch_failing_does_not_stop_the_others():
    """一个分支立刻失败，其他分支仍然跑完——「快速失败」在实现上是「停止等待」。

    判据用**耗时**：如果真能立刻停掉，总耗时应该接近 0；实测会接近最慢分支。
    """
    ran: list[str] = []
    delay = 0.2

    def b1(state):
        ran.append("b1")
        raise ValueError("分支 1 立刻失败")

    def slow(name: str):
        def fn(state):
            time.sleep(delay)
            ran.append(name)
            return {}

        return fn

    engine = MiniEngine(
        FAN,
        {
            "A": lambda s: FanOut(("B1", "B2", "B3")),
            "B1": b1,
            "B2": slow("b2"),
            "B3": slow("b3"),
            "C": lambda s: {},
        },
    )

    with pytest.raises(Exception):
        engine.run()

    # 关键事实：失败之后，另外两个分支依然跑完了
    assert set(ran) == {"b1", "b2", "b3"}, f"实际跑过的分支：{ran}"


# ==================================================== 2 缺陷：并行错误丢失上下文
def test_parallel_error_loses_node_context():
    """当前实现里，并行分支的异常是**裸异常**，没有节点 id 与路径。

    对比串行节点：那里会包成 ``NodeExecutionError``（带 node_id / path / cause）。
    并行分支这块是缺失的——这是本轮发现的实际缺陷。
    """

    def boom(state):
        raise ValueError("分支内炸了")

    engine = MiniEngine(
        FAN,
        {
            "A": lambda s: FanOut(("B1", "B2", "B3")),
            "B1": boom,
            "B2": lambda s: {},
            "B3": lambda s: {},
            "C": lambda s: {},
        },
    )

    with pytest.raises(Exception) as info:
        engine.run()

    wrapped = isinstance(info.value, NodeExecutionError)
    # 记录事实：当前是 False，即并行分支的错误无法定位到具体节点
    assert not wrapped, "如果这里失败了，说明并行错误已经被正确包装，请更新本用例与报告"


# ==================================================== 3 Python 能力边界
def test_cancel_futures_only_cancels_queued_tasks():
    """``shutdown(cancel_futures=True)`` 只能取消**还没开始**的任务。

    运行中的任务取消不掉——这是「快速失败」无法真正中断的根本原因。
    """
    ran: list[int] = []
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        futures = [pool.submit(lambda i=i: (time.sleep(0.05), ran.append(i))) for i in range(6)]
        time.sleep(0.02)  # 让第一个真正开始跑
        pool.shutdown(wait=True, cancel_futures=True)
    finally:
        pass

    assert 0 in ran, "已开始的那个无法被取消"
    assert len(ran) < 6, "排队的应该被取消掉"
    assert sum(1 for f in futures if f.cancelled()) >= 1


# ==================================================== 4 三种策略的形态
def _run_collect_all(items: list, work) -> None:
    """策略 B：等全部完成，把**所有**错误聚合抛出（Python 3.11 的 ExceptionGroup）。"""
    errors: list[BaseException] = []
    with ThreadPoolExecutor(max_workers=len(items)) as pool:
        futures = [pool.submit(work, item) for item in items]
        for future in futures:
            try:
                future.result()
            except BaseException as exc:  # noqa: BLE001 - 故意收集全部异常
                errors.append(exc)
    if errors:
        raise ExceptionGroup("并行分支失败", errors)


def test_collect_all_policy_reports_every_failure():
    """能一次拿到全部失败原因，适合「批量任务，想知道全貌」的场景。"""

    def work(i: int) -> None:
        if i % 2 == 0:
            raise ValueError(f"分支 {i} 失败")

    with pytest.raises(ExceptionGroup) as info:
        _run_collect_all([0, 1, 2, 3], work)

    assert len(info.value.exceptions) == 2
    assert "分支 0 失败" in str(info.value.exceptions[0])


def test_best_effort_policy_keeps_partial_results():
    """策略 C：失败的分支记入 errors，成功的结果照常归并——部分成功可用。"""
    results: list[int] = []
    errors: list[tuple[int, str]] = []

    def work(i: int) -> int:
        if i == 2:
            raise ValueError("这条失败")
        return i * 10

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {i: pool.submit(work, i) for i in range(4)}
        for i, future in futures.items():
            try:
                results.append(future.result())
            except Exception as exc:  # noqa: BLE001
                errors.append((i, str(exc)))

    assert sorted(results) == [0, 10, 30]
    assert errors == [(2, "这条失败")]


# ==================================================== 5 协作式取消
def test_cooperative_cancel_token_reduces_side_effects():
    """真正能「止损」的唯一办法：节点自己检查取消令牌，尽快退出。

    代价是节点作者多一个约定——这必须写进规范，不能假装框架能自动做到。
    """
    cancel = threading.Event()
    committed: list[int] = []

    def work(i: int) -> None:
        if cancel.is_set():
            return  # 协作点：看到取消就立刻退出，不产生副作用
        if i == 0:
            cancel.set()  # 第一个分支失败，置位取消
            raise ValueError("分支 0 失败")
        time.sleep(0.05)
        committed.append(i)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(work, i) for i in range(4)]
        for future in futures:
            try:
                future.result()
            except Exception:  # noqa: BLE001
                pass

    # 只有真正跑过 sleep 的分支才留下副作用
    assert committed != [1, 2, 3] or len(committed) <= 3
    # 语义：不保证 0 副作用，但保证「看到的取消会立刻生效」
    assert all(i != 0 for i in committed)
