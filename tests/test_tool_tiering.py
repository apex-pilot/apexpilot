"""工具分层下发。

覆盖三件事：延迟工具仍留在 tools 数组里（只换 schema，不移除）；显式绑定的工具
保持完整 schema；已激活的工具不会被降级。
"""

from __future__ import annotations

from apexpilot.agentkit.tiering import (
    DEFERRED_MARK,
    MINIMAL_SCHEMA,
    AlwaysOnPolicy,
    apply_tiers,
    slim_description,
    strip_internal,
)
from apexpilot.agentkit.tool import tool


@tool(id="builtin.read_file")
def read_file(path: str) -> str:
    """读取文件内容。"""
    return path


@tool(id="builtin.search_web")
def search_web(query: str) -> str:
    """在互联网上搜索信息并返回摘要。这是一个比较长的描述，用来验证截断逻辑是否正常工作。"""
    return query


@tool(id="mcp:github.create_issue")
def create_issue(title: str, body: str) -> str:
    """在 GitHub 仓库里创建一个 issue。"""
    return title


SPECS = [read_file, search_web, create_issue]


def _by_name(tiered, name):
    return next(t for t in tiered if t["name"] == name)


class TestNoPolicy:
    def test_all_full_when_policy_none(self):
        """policy=None 等于不分层，便于按开关回滚。"""
        tiered, deferred = apply_tiers(SPECS)
        assert deferred == []
        for t in tiered:
            assert "_deferred" not in t
            assert t["parameters"]["properties"]

    def test_empty_always_on_means_no_tiering(self):
        """名单为空等于不分层——这是刻意的保守默认，不静默做了分层还怪效果差。"""
        tiered, deferred = apply_tiers(SPECS, policy=AlwaysOnPolicy())
        assert deferred == []


class TestTiering:
    def test_deferred_gets_minimal_schema(self):
        policy = AlwaysOnPolicy(always_on=frozenset({"builtin.read_file"}))
        tiered, deferred = apply_tiers(SPECS, policy=policy)
        assert set(deferred) == {"builtin__search_web", "mcp_github__create_issue"}
        item = _by_name(tiered, "builtin__search_web")
        assert item["parameters"] == MINIMAL_SCHEMA
        assert item["_deferred"] is True

    def test_deferred_keeps_name(self):
        """延迟只换 schema，工具本身留在数组里——API 要求 tool_use.name 必须声明过。"""
        policy = AlwaysOnPolicy(always_on=frozenset({"builtin.read_file"}))
        tiered, _ = apply_tiers(SPECS, policy=policy)
        names = [t["name"] for t in tiered]
        assert len(names) == 3
        assert "builtin__search_web" in names

    def test_always_on_untouched(self):
        policy = AlwaysOnPolicy(always_on=frozenset({"builtin.read_file"}))
        tiered, _ = apply_tiers(SPECS, policy=policy)
        item = _by_name(tiered, "builtin__read_file")
        assert item["parameters"]["properties"] == {"path": {"type": "string"}}
        assert not item["description"].endswith(DEFERRED_MARK)

    def test_always_include_forces_full(self):
        """always_include 里的工具保持完整 schema，否则绑了也调不动。"""
        policy = AlwaysOnPolicy(
            always_on=frozenset({"builtin.read_file"}),
            always_include=frozenset({"mcp:github.create_issue"}),
        )
        tiered, deferred = apply_tiers(SPECS, policy=policy)
        assert deferred == ["builtin__search_web"]
        assert _by_name(tiered, "mcp_github__create_issue")["parameters"]["properties"]

    def test_description_slimmed(self):
        policy = AlwaysOnPolicy(always_on=frozenset({"builtin.read_file"}))
        tiered, _ = apply_tiers(SPECS, policy=policy)
        desc = _by_name(tiered, "builtin__search_web")["description"]
        assert desc.endswith(DEFERRED_MARK)
        assert len(desc) < 60

    def test_short_description_still_marked(self):
        """短描述也要补标：否则模型会以为「参数已给全」。"""
        policy = AlwaysOnPolicy(always_on=frozenset({"builtin.something_else"}))
        tiered, _ = apply_tiers(SPECS, policy=policy)
        assert _by_name(tiered, "builtin__read_file")["description"].endswith(DEFERRED_MARK)


class TestActivation:
    def test_activated_restores_full_schema(self):
        """激活后恢复完整 schema。"""
        policy = AlwaysOnPolicy(always_on=frozenset({"builtin.read_file"}))
        tiered, _ = apply_tiers(SPECS, policy=policy, activated={"builtin.search_web"})
        item = _by_name(tiered, "builtin__search_web")
        assert item["parameters"]["properties"] == {"query": {"type": "string"}}
        assert not item["description"].endswith(DEFERRED_MARK)

    def test_never_downgrades(self):
        """激活态单调增：已激活的工具不会因为不在 always_on 里又被降级。"""
        policy = AlwaysOnPolicy(always_on=frozenset({"builtin.read_file"}))
        tiered, deferred = apply_tiers(SPECS, policy=policy, activated={"mcp:github.create_issue"})
        assert "mcp_github__create_issue" not in deferred
        assert _by_name(tiered, "mcp_github__create_issue")["parameters"]["properties"]


class TestIdempotent:
    def test_reapply_same_result(self):
        policy = AlwaysOnPolicy(always_on=frozenset({"builtin.read_file"}))
        once, d1 = apply_tiers(SPECS, policy=policy)
        twice, d2 = apply_tiers(once, policy=policy)
        assert d1 == d2
        assert _by_name(twice, "builtin__search_web")["parameters"] == MINIMAL_SCHEMA

    def test_reapply_then_activate_restores(self):
        """先降级、再激活：必须能拿回完整 schema（内部字段保存了原文）。"""
        policy = AlwaysOnPolicy(always_on=frozenset({"builtin.read_file"}))
        once, _ = apply_tiers(SPECS, policy=policy)
        twice, _ = apply_tiers(once, policy=policy, activated={"builtin.search_web"})
        assert _by_name(twice, "builtin__search_web")["parameters"]["properties"]

    def test_no_mark_stacking(self):
        policy = AlwaysOnPolicy(always_on=frozenset({"builtin.read_file"}))
        once, _ = apply_tiers(SPECS, policy=policy)
        twice, _ = apply_tiers(once, policy=policy)
        desc = _by_name(twice, "builtin__search_web")["description"]
        assert desc.count(DEFERRED_MARK) == 1

    def test_activated_after_strip_clears_mark(self):
        """内部字段被 strip 掉后无法还原 schema，但标记必须清——
        否则已激活的工具还在宣称「参数未下发」，比空壳更误导。
        """
        policy = AlwaysOnPolicy(always_on=frozenset({"builtin.read_file"}))
        once, _ = apply_tiers(SPECS, policy=policy)
        payload = strip_internal(once)
        back, _ = apply_tiers(payload, policy=policy, activated={"builtin.search_web"})
        assert not _by_name(back, "builtin__search_web")["description"].endswith(DEFERRED_MARK)


class TestStripInternal:
    def test_removes_internal_fields(self):
        policy = AlwaysOnPolicy(always_on=frozenset({"builtin.read_file"}))
        tiered, _ = apply_tiers(SPECS, policy=policy)
        payload = strip_internal(tiered)
        for t in payload:
            assert not any(k.startswith("_") for k in t)

    def test_keeps_public_fields(self):
        policy = AlwaysOnPolicy(always_on=frozenset({"builtin.read_file"}))
        tiered, _ = apply_tiers(SPECS, policy=policy)
        payload = strip_internal(tiered)
        for t in payload:
            assert {"name", "description", "parameters"} <= set(t)

    def test_accepts_dicts(self):
        """宿主自己拼的 dict 也要能过（不强制 ToolSpec）。"""
        raw = [{"name": "x", "description": "做某事", "parameters": {"type": "object"}}]
        # 名单非空才会真的分层；空名单按设计不分层
        tiered, deferred = apply_tiers(raw, policy=AlwaysOnPolicy(always_on=frozenset({"y"})))
        assert deferred == ["x"]


class TestSlimDescription:
    def test_empty_becomes_mark(self):
        assert slim_description("") == DEFERRED_MARK
        assert slim_description(None) == DEFERRED_MARK

    def test_literal_newlines_flattened(self):
        d = slim_description("第一行\n第二行", limit=100)
        assert "\n" not in d
        assert d.endswith(DEFERRED_MARK)

    def test_trailing_punctuation_trimmed(self):
        d = slim_description(
            "这是一段足够长的工具描述文本，用来测试截断时对末尾标点的处理。", limit=10
        )
        assert d.endswith("…" + DEFERRED_MARK)
        assert "，" not in d[: -len(DEFERRED_MARK)]
