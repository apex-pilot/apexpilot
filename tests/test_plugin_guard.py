"""静态扫描**引擎**的行为契约（规则表由调用方给）

这里测的是引擎，不是宿主的策略 —— 所以用例自带一套最小策略：同一个 ``import os``
在不同策略下结论不同，正好用来证明「引擎不含产品规则」这件事没被写死回去。

宿主的真实策略（``server/extensions/ast_guard.py``）另有测试覆盖（生成器、
报告、路由那些链路上）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from apexpilot.plugin.guard import ScanPolicy, scan_file, scan_source

STRICT = ScanPolicy(
    allowed_modules=frozenset({"json", "urllib.parse"}),
    banned_modules={"os": "系统调用与文件操作", "urllib": "出网必须走 ctx"},
    banned_calls={"eval": "动态求值", "open": "文件读写"},
    banned_attrs={"__globals__": "逃逸跳板"},
    warn_attrs={"__class__": "类型自省"},
)

LOOSE = ScanPolicy(
    allowed_modules=frozenset({"os", "json"}),
    banned_modules={},
    banned_calls={},
    banned_attrs={},
    warn_attrs={},
)


def _codes(result) -> list[str]:
    return [i.code for i in result.issues]


# ── import 判定 ────────────────────────────────────────────────────────


def test_banned_module_root_match_blocks_submodules():
    r = scan_source("import urllib.request\n", policy=STRICT)
    assert not r.ok
    assert "banned-import" in _codes(r)


def test_exact_allow_wins_over_banned_root():
    # urllib 被拉黑，但 urllib.parse 只做字符串处理，必须放行
    r = scan_source("from urllib.parse import urlencode\n", policy=STRICT)
    assert r.ok, "精确白名单必须优先于根模块禁用，否则误伤 urllib.parse"


def test_unknown_module_is_error_with_hint():
    r = scan_source("import numpy\n", policy=STRICT)
    assert not r.ok
    assert "unknown-import" in _codes(r)
    assert "ctx.http" in r.errors[0].message


def test_relative_import_is_rejected():
    r = scan_source("from . import helpers\n", policy=STRICT)
    assert not r.ok
    assert "relative-import" in _codes(r)


def test_dotted_submodule_of_allowed_root_passes():
    r = scan_source("import json.decoder\n", policy=STRICT)
    assert r.ok


# ── 调用与属性 ────────────────────────────────────────────────────────


def test_banned_call_by_name_and_by_attribute():
    r = scan_source("eval('1')\nobj.open('x')\n", policy=STRICT)
    assert [i.code for i in r.errors] == ["banned-call", "banned-call"]


def test_banned_attr_is_error_and_warn_attr_is_warning():
    r = scan_source("f.__globals__\nobj.__class__\n", policy=STRICT)
    assert [i.code for i in r.errors] == ["banned-attr"]
    assert [i.code for i in r.warnings] == ["suspicious-attr"]
    # warning 不阻断
    r2 = scan_source("obj.__class__\n", policy=STRICT)
    assert r2.ok and len(r2.warnings) == 1


# ── 结构性错误也要结构化回传 ──────────────────────────────────────────


def test_syntax_error_becomes_issue_not_exception():
    r = scan_source("def broken(:\n", policy=STRICT)
    assert not r.ok
    assert _codes(r) == ["syntax-error"]
    assert r.issues[0].line == 1


def test_missing_file_is_io_error(tmp_path: Path):
    r = scan_file(tmp_path / "nope.py", policy=STRICT)
    assert not r.ok
    assert _codes(r) == ["io-error"]


def test_scan_file_reads_utf8(tmp_path: Path):
    p = tmp_path / "tool.py"
    p.write_text("import json\n", encoding="utf-8")
    assert scan_file(p, policy=STRICT).ok


# ── 引擎与策略分离 ────────────────────────────────────────────────────


def test_same_source_different_policy_different_verdict():
    source = "import os\n"
    assert not scan_source(source, policy=STRICT).ok
    assert scan_source(source, policy=LOOSE).ok, "引擎不该内置任何产品策略"


# ── 回喂文案 ──────────────────────────────────────────────────────────


def test_feedback_lists_errors_and_appends_hint():
    r = scan_source("import os\n", policy=STRICT)
    text = r.feedback_for_ai(hint=STRICT.feedback_hint)
    assert "第 1 行" in text
    assert "ctx.http.get/post" in text


def test_feedback_is_empty_when_clean():
    assert scan_source("import json\n", policy=STRICT).feedback_for_ai() == ""


def test_result_serializes_to_json_friendly_dict():
    r = scan_source("import os\nobj.__class__\n", policy=STRICT)
    payload = r.to_dict()
    assert payload["ok"] is False
    assert payload["errors"][0]["severity"] == "error"
    assert payload["warnings"][0]["severity"] == "warning"


@pytest.mark.parametrize("code", ["pass\n", "x = {'a': 1}\n"])
def test_harmless_code_is_clean(code: str) -> None:
    assert scan_source(code, policy=STRICT).ok
