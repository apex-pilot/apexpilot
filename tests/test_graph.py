"""图结构校验：入口、边端点、自环、不可达、schema 版本、节点重复各一例。"""

from __future__ import annotations

import pytest

from apexpilot.kernel import EdgeSpec, GraphSpec, GraphValidator, NodeSpec
from apexpilot.kernel.errors import (
    DuplicateNodeError,
    GraphSchemaTooNewError,
    GraphValidationError,
    UnreachableNodeError,
)


def _node(node_id: str) -> NodeSpec:
    return NodeSpec(id=node_id, type="llm")


def _graph(
    nodes: tuple[str, ...],
    edges: tuple[tuple[str, str], ...],
    entry: str = "a",
    schema_version: int = 1,
) -> GraphSpec:
    return GraphSpec(
        id="graph.demo",
        nodes=tuple(_node(node_id) for node_id in nodes),
        edges=tuple(EdgeSpec(source=source, target=target) for source, target in edges),
        entry=entry,
        schema_version=schema_version,
    )


# ---------------------------------------------------------------------- 通过
def test_valid_graph_passes() -> None:
    spec = _graph(("a", "b", "c"), (("a", "b"), ("b", "c")))

    GraphValidator().validate(spec)  # 不抛即通过


# ------------------------------------------------------------------ 入口缺失
def test_missing_entry_is_reported_with_entry_id() -> None:
    spec = _graph(("a", "b"), (("a", "b"),), entry="nope")

    with pytest.raises(GraphValidationError) as excinfo:
        GraphValidator().validate(spec)

    assert "nope" in str(excinfo.value)


# ---------------------------------------------------------------- 边端点缺失
def test_edge_with_unknown_target_names_the_edge() -> None:
    spec = _graph(("a", "b"), (("a", "ghost"),))

    with pytest.raises(GraphValidationError) as excinfo:
        GraphValidator().validate(spec)

    message = str(excinfo.value)
    assert "a → ghost" in message
    assert "ghost" in message


def test_edge_with_unknown_source_names_the_edge() -> None:
    spec = _graph(("a", "b"), (("ghost", "b"),))

    with pytest.raises(GraphValidationError) as excinfo:
        GraphValidator().validate(spec)

    assert "ghost → b" in str(excinfo.value)


# ------------------------------------------------------------------------ 自环
def test_self_loop_is_rejected() -> None:
    spec = _graph(("a", "b"), (("a", "a"), ("a", "b")))

    with pytest.raises(GraphValidationError) as excinfo:
        GraphValidator().validate(spec)

    assert "自环" in str(excinfo.value)
    assert "a → a" in str(excinfo.value)


# -------------------------------------------------------------------- 不可达节点
def test_unreachable_node_is_listed() -> None:
    spec = _graph(("a", "b", "island"), (("a", "b"),))

    with pytest.raises(UnreachableNodeError) as excinfo:
        GraphValidator().validate(spec)

    assert "island" in str(excinfo.value)


# --------------------------------------------------------------- schema 版本过新
def test_too_new_schema_version_shows_both_versions() -> None:
    spec = _graph(("a", "b"), (("a", "b"),), schema_version=9)

    with pytest.raises(GraphSchemaTooNewError) as excinfo:
        GraphValidator().validate(spec)

    message = str(excinfo.value)
    assert "9" in message
    assert "1" in message


def test_validator_can_be_told_the_supported_version() -> None:
    spec = _graph(("a", "b"), (("a", "b"),), schema_version=2)

    GraphValidator(supported_schema_version=2).validate(spec)


# -------------------------------------------------------------------- 节点重复
def test_duplicate_node_id_is_rejected() -> None:
    spec = _graph(("a", "b", "b"), (("a", "b"),))

    with pytest.raises(DuplicateNodeError) as excinfo:
        GraphValidator().validate(spec)

    assert "'b'" in str(excinfo.value)


# ------------------------------------------------------------------------ 其他
def test_validator_rejects_non_graph_spec() -> None:
    with pytest.raises(TypeError):
        GraphValidator().validate("not a graph")  # type: ignore[arg-type]


def test_empty_graph_cannot_satisfy_entry() -> None:
    spec = GraphSpec(id="graph.empty", nodes=(), edges=(), entry="a")

    with pytest.raises(GraphValidationError):
        GraphValidator().validate(spec)


# ------------------------------------------------------------ Q-09 节点契约
@pytest.mark.parametrize("bad_version", [0, -1, 1.5, True, "1", None])
def test_node_version_must_be_positive_int(bad_version: object) -> None:
    """``version`` 是 config schema 版本：正整数才有意义（裁决 Q-09）。"""
    with pytest.raises(ValueError):
        NodeSpec(id="a", type="llm", version=bad_version)  # type: ignore[arg-type]


def test_node_version_defaults_to_one() -> None:
    assert NodeSpec(id="a", type="llm").version == 1


def test_edge_router_is_a_function_name_not_an_expression() -> None:
    """``router`` 存的是注册函数名，不是表达式字符串（裁决 Q-09 §5.2）。"""
    edge = EdgeSpec(source="a", target="b", router="is_high_risk")

    assert edge.router == "is_high_risk"
    # 旧名字作为只读别名保留，语义已从「表达式」变为「函数名」
    assert edge.condition == "is_high_risk"


def test_edge_without_router_is_unconditional() -> None:
    assert EdgeSpec(source="a", target="b").router is None


@pytest.mark.parametrize("bad_router", ["", "   ", 123])
def test_edge_rejects_invalid_router(bad_router: object) -> None:
    with pytest.raises(ValueError):
        EdgeSpec(source="a", target="b", router=bad_router)  # type: ignore[arg-type]


def test_validator_does_not_interpret_router_names() -> None:
    """结构校验只存名字，不认识路由函数——函数是否存在由装配期判定。"""
    spec = GraphSpec(
        id="graph.router",
        nodes=(_node("a"), _node("b")),
        edges=(EdgeSpec(source="a", target="b", router="anything_goes"),),
        entry="a",
    )

    GraphValidator().validate(spec)  # 不报错即说明内核没有解析它
