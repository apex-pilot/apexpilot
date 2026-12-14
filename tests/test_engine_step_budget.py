"""步数预算（``max_steps``）：构造期默认值 + 本次运行的覆盖值。

锁住四件事：

1. 覆盖值**只作用于这一次运行**，不写回 ``self``——一个引擎实例被所有会话共享，
   写到实例上会让并发会话盯同一个计数器；
2. 不传覆盖值时就沿用构造期默认值（覆盖不是永久生效，也不是全局生效）；
3. 非法覆盖值（< 1）在**开跑前**就报错，而不是执行到一半变成「超过步数预算」——
   后者会把「参数写错了」伪装成「模型在打转」；
4. 覆盖值必须传进并行分支里临时构造的子图引擎，否则子图按旧预算跑。
"""

from __future__ import annotations

import pytest

from apexpilot.agentkit.engine import (
    Engine,
    FanOut,
    LoopDetectedError,
    NodeExecutionError,
    NodeRegistry,
    RouterRegistry,
)
from apexpilot.agentkit.engine.arunner import AsyncEngine
from apexpilot.kernel import EdgeSpec, GraphSpec, NodeDecl, NodeSpec


def _chain(node_ids: tuple[str, ...], graph_id: str = "g") -> GraphSpec:
    """一条链：a → b → …（最后一个是终点，没有出边）。"""
    return GraphSpec(
        id=graph_id,
        nodes=tuple(NodeSpec(id=n, type=n) for n in node_ids),
        edges=tuple(EdgeSpec(source=s, target=t) for s, t in zip(node_ids, node_ids[1:])),
        entry=node_ids[0],
    )


def _loop(graph_id: str = "loop") -> GraphSpec:
    """a ⇄ b：走不到终点，只能靠步数预算收场。"""
    return GraphSpec(
        id=graph_id,
        nodes=(NodeSpec(id="a", type="a"), NodeSpec(id="b", type="b")),
        edges=(EdgeSpec(source="a", target="b"), EdgeSpec(source="b", target="a")),
        entry="a",
    )


def _registries(*node_types: str) -> tuple[NodeRegistry, RouterRegistry]:
    registry = NodeRegistry(app_id="test.step_budget")
    for node_type in node_types:
        registry.register(NodeDecl(type=node_type, versions=(1,)), lambda cfg, st: {})
    return registry, RouterRegistry()


def _counter_registries(*node_types: str) -> tuple[NodeRegistry, RouterRegistry]:
    """每个节点都改状态的注册表。

    循环图必须用这个：状态指纹不变时，引擎先报的是「环检测」（状态在原地打转），
    根本走不到步数预算那一步。计数递增能让图上循环、但状态每轮都不同。
    """

    registry = NodeRegistry(app_id="test.step_budget.cycle")

    def bump(cfg, st):
        return {"n": st.get("n", 0) + 1}

    for node_type in node_types:
        registry.register(NodeDecl(type=node_type, versions=(1,)), bump)
    return registry, RouterRegistry()


# ---------------------------------------------------------------- 同步版
def test_override_lowers_budget_for_this_run_only() -> None:
    nodes, routers = _counter_registries("a", "b")
    engine = Engine(_loop(), nodes, routers, max_steps=100)

    with pytest.raises(LoopDetectedError) as info:
        engine.run(max_steps=1)
    assert "超过步数预算 1" in str(info.value)

    # 覆盖值不能写回实例：下一次不传就该回到构造期的 100
    with pytest.raises(LoopDetectedError) as again:
        engine.run()
    assert "超过步数预算 100" in str(again.value)


def test_override_can_raise_budget() -> None:
    """构造期预算紧、这一轮要跑长链：覆盖值必须真的放宽预算。"""
    nodes, routers = _registries("a", "b", "c", "d")
    engine = Engine(_chain(("a", "b", "c", "d")), nodes, routers, max_steps=2)

    with pytest.raises(LoopDetectedError):
        engine.run()

    result = engine.run(max_steps=10)

    assert result.status == "done"
    assert result.path == ("a", "b", "c", "d")


@pytest.mark.parametrize("bad", [0, -1])
def test_invalid_override_is_rejected_before_running(bad: int) -> None:
    """0 步预算等于「一个节点都不许跑」，那是参数错误，不是预算耗尽。"""
    nodes, routers = _registries("a", "b")
    engine = Engine(_loop(), nodes, routers)

    with pytest.raises(ValueError, match="max_steps 至少为 1"):
        engine.run(max_steps=bad)


# ---------------------------------------------------------------- 异步版
async def test_async_override_lowers_budget_for_this_run_only() -> None:
    nodes, routers = _counter_registries("a", "b")
    engine = AsyncEngine(_loop(), nodes, routers, max_steps=100)

    with pytest.raises(LoopDetectedError) as info:
        await engine.arun(max_steps=1)
    assert "超过步数预算 1" in str(info.value)

    with pytest.raises(LoopDetectedError) as again:
        await engine.arun()
    assert "超过步数预算 100" in str(again.value)


async def test_async_override_can_raise_budget() -> None:
    nodes, routers = _registries("a", "b", "c", "d")
    engine = AsyncEngine(_chain(("a", "b", "c", "d")), nodes, routers, max_steps=2)

    with pytest.raises(LoopDetectedError):
        await engine.arun()

    result = await engine.arun(max_steps=10)

    assert result.status == "done"
    assert result.path == ("a", "b", "c", "d")


@pytest.mark.parametrize("bad", [0, -1])
async def test_async_invalid_override_is_rejected_before_running(bad: int) -> None:
    nodes, routers = _registries("a", "b")
    engine = AsyncEngine(_loop(), nodes, routers)

    with pytest.raises(ValueError, match="max_steps 至少为 1"):
        await engine.arun(max_steps=bad)


# ---------------------------------------------------------------- 并行分支
def _fanout_with_subgraph(*, sub_nodes: tuple[str, ...]) -> tuple[GraphSpec, dict]:
    """主图扇出一个分支，分支是一个子图（长链，用来区分预算够不够）。"""
    main = GraphSpec(
        id="main",
        nodes=(
            NodeSpec(id="fan", type="fan"),
            NodeSpec(id="branch", type="SUB"),
            NodeSpec(id="done", type="done"),
        ),
        edges=(
            EdgeSpec(source="fan", target="branch"),
            EdgeSpec(source="fan", target="done"),
            EdgeSpec(source="branch", target="done"),
        ),
        entry="fan",
    )
    return main, {"SUB": _chain(sub_nodes, graph_id="sub")}


def test_override_reaches_parallel_subgraph_engine() -> None:
    """并行分支里临时构造的子图引擎必须继承本次预算，否则子图按旧预算跑。

    子图是 4 节点长链：预算 3 跑不完、预算 10 跑得完。两个结果一对比，就能区分
    「预算传进子图了」和「子图还在用构造期值」。
    """
    main, subgraphs = _fanout_with_subgraph(sub_nodes=("s1", "s2", "s3", "s4"))
    nodes, routers = _registries("done", "s1", "s2", "s3", "s4")
    nodes.register(NodeDecl(type="fan", versions=(1,)), lambda cfg, st: FanOut(("branch",)))
    engine = Engine(
        main,
        nodes,
        routers,
        subgraphs=subgraphs,
        max_steps=10,
    )

    # 预算 10：主图和子图都够用
    assert engine.run(max_steps=10).status == "done"

    # 预算 3：子图 4 个节点跑不完，错误必须落在 branch 上并带本次预算
    with pytest.raises(NodeExecutionError) as info:
        engine.run(max_steps=3)
    assert info.value.branch == "branch"
    assert "超过步数预算 3" in str(info.value)

    # 构造期值没被污染
    assert engine.run().status == "done"


async def test_async_override_reaches_parallel_subgraph_engine() -> None:
    main, subgraphs = _fanout_with_subgraph(sub_nodes=("s1", "s2", "s3", "s4"))
    nodes, routers = _registries("done", "s1", "s2", "s3", "s4")
    nodes.register(NodeDecl(type="fan", versions=(1,)), lambda cfg, st: FanOut(("branch",)))
    engine = AsyncEngine(
        main,
        nodes,
        routers,
        subgraphs=subgraphs,
        max_steps=10,
    )

    assert (await engine.arun(max_steps=10)).status == "done"

    # 异步 fail_fast 用 asyncio.gather，分支异常**原样上抛**（同步版才包成
    # NodeExecutionError(branch=...)）。这里两种都接受，只锁「预算是本次传入的」。
    with pytest.raises((NodeExecutionError, LoopDetectedError)) as info:
        await engine.arun(max_steps=3)
    assert "超过步数预算 3" in str(info.value)

    assert (await engine.arun()).status == "done"
