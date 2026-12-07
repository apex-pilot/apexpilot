"""重放 C 层：「同结果」的口径 + 节点级比对。

C 层的价值全在口径上。这些用例守的是口径的边界：

1. 没声明的差异项**必须**报出来（默认忽略太多 = 永远绿的装饰）；
2. 声明的忽略项/归一化**必须**真的生效（否则没人愿意用它）；
3. 缺节点、多节点都算不一致（重跑没跑到 / 图变了，都不是「相同」）；
4. 差异要精确到嵌套路径，并且有上限（否则报告读不完）。
"""

from __future__ import annotations

import pytest

from apexpilot.agentkit.replay import (
    DeterminismPolicy,
    diff_states,
    verify_replay,
)


def test_identical_runs_are_consistent() -> None:
    states = {"plan": {"steps": ["a", "b"], "n": 2}, "act": {"done": True}}
    report = verify_replay(states, states)
    assert report.ok is True
    assert report.compared_nodes == ("act", "plan")
    assert report.mismatches == ()
    assert "重放一致" in report.summary()


def test_value_difference_is_reported_with_path() -> None:
    report = verify_replay({"act": {"result": {"answer": 42}}}, {"act": {"result": {"answer": 43}}})
    assert report.ok is False
    mismatch = report.mismatches[0]
    assert mismatch.node == "act"
    assert mismatch.path == "result.answer"  # 精确到嵌套位置，否则等于没说
    assert mismatch.original == 42
    assert mismatch.replayed == 43


def test_list_element_difference_uses_index_path() -> None:
    diffs, _ = diff_states({"items": [1, 2, 3]}, {"items": [1, 9, 3]}, node="n")
    assert diffs[0].path == "items[1]"


def test_volatile_keys_must_be_declared_not_assumed() -> None:
    """时间戳默认**不**被忽略：默默忽略会让「结果不同」永远看不见。"""
    left = {"act": {"created_at": "2026-01-01", "value": 1}}
    right = {"act": {"created_at": "2026-01-02", "value": 1}}

    assert verify_replay(left, right).ok is False
    policy = DeterminismPolicy(ignore=frozenset({"created_at"}))
    assert verify_replay(left, right, policy=policy).ok is True


def test_normalizer_keeps_value_in_comparison_after_transform() -> None:
    left = {"act": {"elapsed": 10, "value": 1}}
    right = {"act": {"elapsed": 12, "value": 1}}
    # 归一化到 10ms 桶：10 与 12 落同一个桶 → 一致
    policy = DeterminismPolicy(normalizers={"elapsed": lambda value: value // 10})
    # 归一化之后**仍然参与比较**：只是先变换，不是忽略
    assert verify_replay(left, right, policy=policy).ok is True

    other = {"act": {"elapsed": 20, "value": 1}}
    assert verify_replay(left, other, policy=policy).ok is False


def test_missing_and_extra_nodes_both_break_consistency() -> None:
    original = {"plan": {"a": 1}, "act": {"b": 2}}
    replayed = {"plan": {"a": 1}, "report": {"c": 3}}
    report = verify_replay(original, replayed)
    assert report.ok is False
    assert report.missing_in_replay == ("act",)
    assert report.extra_in_replay == ("report",)
    assert report.compared_nodes == ("plan",)
    assert "缺少节点" in report.summary() and "多出节点" in report.summary()


def test_missing_key_is_distinguished_from_value_change() -> None:
    diffs, _ = diff_states({"a": 1}, {"b": 1}, node="n")
    assert {item.reason for item in diffs} == {"missing_key"}
    assert {item.path for item in diffs} == {"a", "b"}


def test_length_change_is_reported_as_such() -> None:
    diffs, _ = diff_states({"items": [1, 2]}, {"items": [1]}, node="n")
    assert diffs[0].reason == "length"
    assert "长度 2" in diffs[0].original


def test_float_tolerance_is_opt_in() -> None:
    left = {"act": {"score": 0.1 + 0.2}}
    right = {"act": {"score": 0.3}}
    # 默认精确比较：0.30000000000000004 != 0.3
    assert verify_replay(left, right).ok is False
    assert verify_replay(left, right, policy=DeterminismPolicy(float_tolerance=1e-9)).ok is True


def test_mismatches_are_capped_and_flagged() -> None:
    left = {"act": {f"k{i}": 0 for i in range(10)}}
    right = {"act": {f"k{i}": 1 for i in range(10)}}
    report = verify_replay(left, right, policy=DeterminismPolicy(max_mismatches=3))
    assert len(report.mismatches) == 3
    assert report.truncated is True
    assert "已截断" in report.summary()


def test_report_is_serializable_for_api_and_ui() -> None:
    payload = verify_replay({"act": {"v": 1}}, {"act": {"v": 2}}).as_dict()
    assert payload["ok"] is False
    assert payload["mismatch_count"] == 1
    assert payload["mismatches"][0]["path"] == "v"
    assert payload["policy"]["float_tolerance"] == 0.0


def test_policy_rejects_nonsense_values() -> None:
    with pytest.raises(ValueError):
        DeterminismPolicy(float_tolerance=-1)
    with pytest.raises(ValueError):
        DeterminismPolicy(max_mismatches=0)
