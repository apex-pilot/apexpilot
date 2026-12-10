"""执行期运行时上下文（``Engine.run(runtime=...)``）。

锁住四件事：

1. ``run(runtime=...)`` 传进去的依赖，节点里 ``runtime_get`` 能拿到；
2. 不传时是空映射，节点自己决定缺了怎么办（不假装有默认值）；
3. 执行结束上下文复位——不泄漏到下一次运行，也不污染调用方；
4. 嵌套 ``runtime_scope`` 正确恢复外层。
"""

from __future__ import annotations

import pytest

from apexpilot.agentkit.engine import (
    Engine,
    NodeRegistry,
    RouterRegistry,
    current_runtime,
    runtime_get,
    runtime_scope,
)
from apexpilot.kernel import EdgeSpec, GraphSpec, NodeDecl, NodeSpec


def _spec(*node_ids: str) -> GraphSpec:
    """一条链：a → b → …（最后一个是终点，没有出边）。"""
    return GraphSpec(
        id="g",
        nodes=tuple(NodeSpec(id=n, type=n) for n in node_ids),
        edges=tuple(
            EdgeSpec(source=s, target=t) for s, t in zip(node_ids, node_ids[1:])
        ),
        entry=node_ids[0],
    )


def _engine(**impls) -> Engine:
    registry = NodeRegistry(app_id="test.runtime")
    for node_type, fn in impls.items():
        registry.register(NodeDecl(type=node_type, versions=(1,)), fn)
    return Engine(_spec(*impls), registry, RouterRegistry())


def test_runtime_reaches_the_node() -> None:
    seen: list = []

    def probe(config, state):
        seen.append(runtime_get("session_id"))
        return {}

    _engine(probe=probe).run({}, runtime={"session_id": "s-42"})
    assert seen == ["s-42"]


def test_runtime_carries_non_serializable_objects() -> None:
    """runtime 存在的理由就是装这些东西：连接对象、客户端、会话句柄。"""

    class _Client:
        def ping(self) -> str:
            return "pong"

    seen: list = []

    def probe(config, state):
        seen.append(runtime_get("client").ping())
        return {}

    _engine(probe=probe).run({}, runtime={"client": _Client()})
    assert seen == ["pong"]


def test_missing_runtime_is_empty_not_faked() -> None:
    """不传 runtime 就是空映射——节点自己决定缺了怎么办，引擎不编默认值。"""
    seen: list = []

    def probe(config, state):
        seen.append((dict(current_runtime()), runtime_get("absent", "fallback")))
        return {}

    _engine(probe=probe).run({})
    assert seen == [({}, "fallback")]


def test_runtime_does_not_leak_after_run() -> None:
    """执行结束必须复位：同一个进程里跑下一次不能还看得见上一次的依赖。"""
    seen: list = []

    def probe(config, state):
        seen.append(runtime_get("who"))
        return {}

    engine = _engine(probe=probe)
    engine.run({}, runtime={"who": "first"})
    engine.run({})
    assert seen == ["first", None]
    assert current_runtime() == {}


def test_two_nodes_share_one_runtime() -> None:
    """一次运行只有一个执行环境——节点之间不换 runtime。"""
    seen: dict = {}

    def first(config, state):
        seen["a"] = runtime_get("trace_id")
        return {}

    def second(config, state):
        seen["b"] = runtime_get("trace_id")
        return {}

    _engine(first=first, second=second).run({}, runtime={"trace_id": "t-1"})
    assert seen == {"a": "t-1", "b": "t-1"}


def test_nested_scope_restores_outer() -> None:
    """嵌套时内层结束要回到外层，而不是清空。"""
    with runtime_scope({"level": "outer"}):
        assert runtime_get("level") == "outer"
        with runtime_scope({"level": "inner"}):
            assert runtime_get("level") == "inner"
        assert runtime_get("level") == "outer"
    assert current_runtime() == {}


# ── 异步执行器 ────────────────────────────────────────────────────────


def test_async_engine_is_exported() -> None:
    """``AsyncEngine`` 是宿主用异步节点时的**唯一**入口，必须在包的公开面上。"""
    from apexpilot.agentkit.engine import AsyncEngine

    assert issubclass(AsyncEngine, Engine)


@pytest.mark.asyncio
async def test_async_engine_provides_runtime_and_sink() -> None:
    """异步节点里 ``runtime_get`` 与 ``emit`` 都要可用。

    协程版不走 ``run``，作用域要自己建；漏了的表现是两者都静默拿到空值/丢弃，
    不报错——所以这条用例比同步版的那几条更值得存在。
    """
    from apexpilot.agentkit.engine import AsyncEngine
    from apexpilot.agentkit.engine.events import emit

    seen: dict = {}

    async def probe(config, state):
        seen["runtime"] = runtime_get("session_id")
        seen["offset"] = emit("tool_started", {"name": "x"})
        return {}

    events: list = []
    registry = NodeRegistry(app_id="test.async_runtime")
    registry.register(NodeDecl(type="probe", versions=(1,)), probe)
    engine = AsyncEngine(_spec("probe"), registry, RouterRegistry())

    await engine.arun(
        {},
        runtime={"session_id": "s-async"},
        on_event=lambda t, p, c=None: (events.append((t, dict(p))), len(events))[1],
    )

    assert seen["runtime"] == "s-async"
    assert seen["offset"] >= 0, "异步路径下业务事件必须真的送到 sink"
    assert ("tool_started", {"name": "x"}) in events
