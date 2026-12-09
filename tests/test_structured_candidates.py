"""多候选 JSON 提取：从「模型多说了两句」「输出被截断」这类真实响应里挑对结构。

这三个能力原本只有 server 的 structured.py 有（它的注释写得很清楚：被截断的输出
常能被解析出一个完整的内层片段，盲取会让校验报「缺少必填字段」并掩盖真实原因），
现在上收到 SDK——任何用结构化输出的宿主都会撞上截断。
"""

from __future__ import annotations

import pytest

from apexpilot.agentkit.structured import (
    extract_json_for_schema,
    iter_json_candidates,
    parse_json_text,
)

SCENES_ENVELOPE = {
    "type": "object",
    "required": ["scenes"],
    "properties": {
        "scenes": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["title"],
                "properties": {"title": {"type": "string"}},
            },
        }
    },
}


def test_iter_finds_multiple_candidates_outer_first():
    text = '前置说明：{"a": 1} 后面还有 {"b": {"c": 2}}'
    got = iter_json_candidates(text)
    assert got[0] == {"a": 1}
    assert {"b": {"c": 2}} in got


def test_iter_tolerates_fenced_block():
    text = '```json\n{"k": "v"}\n```'
    assert iter_json_candidates(text) == [{"k": "v"}]


def test_iter_empty_text():
    assert iter_json_candidates("") == []
    assert iter_json_candidates("完全没有 JSON") == []


def test_parse_json_text_accepts_prefix_prose():
    """模型前面加一句「好的，结果如下：」也要能解析。"""
    assert parse_json_text('好的，结果如下：{"k": 1}') == {"k": 1}


def test_parse_json_text_raises_on_garbage():
    with pytest.raises(ValueError, match="未找到可解析"):
        parse_json_text("这不是 JSON")


def test_truncated_envelope_falls_back_to_inner_fragment_with_diagnosis():
    """信封被截断时命中的是内层片段——错误信息必须说清这一点。

    这是最容易误判的场景：模型明明输出了 scenes 的第一项，校验却报「缺少
    scenes」，不说清楚就会让人以为是模型理解错了。
    """
    truncated = '{"scenes": [{"title": "开场"}, {"title": "第二场'
    data, errors = extract_json_for_schema(truncated, SCENES_ENVELOPE)

    assert data == {"title": "开场"}, "应命中能完整闭合的内层片段"
    assert errors, "内层片段不符合信封 schema，必须报错"
    assert any("scenes" in e for e in errors), "要指出缺少 scenes"
    assert any("截断" in e for e in errors), "要提示疑似截断"


def test_valid_envelope_passes_without_errors():
    text = '{"scenes": [{"title": "开场"}]}'
    data, errors = extract_json_for_schema(text, SCENES_ENVELOPE)
    assert errors == []
    assert data == {"scenes": [{"title": "开场"}]}


def test_prefers_candidate_that_satisfies_schema():
    """文本里有多个结构时，选通过校验的那个，而不是位置最前的。

    真实场景：模型先复述了一个示例，再给出真答案。
    """
    # 前者缺 title（items 校验不过），后者才是真答案
    text = '示例格式：{"scenes": [{"title": 123}]} 实际结果：{"scenes": [{"title": "真答案"}]}'
    data, errors = extract_json_for_schema(text, SCENES_ENVELOPE)
    assert errors == []
    assert data == {"scenes": [{"title": "真答案"}]}


def test_empty_text_reports_empty():
    data, errors = extract_json_for_schema("   ", SCENES_ENVELOPE)
    assert data is None
    assert errors == ["输出为空"]


def test_no_schema_returns_first_candidate():
    """不传 schema 时不做择优，直接给最外层候选。"""
    data, errors = extract_json_for_schema('{"a": 1}', None)
    assert errors == []
    assert data == {"a": 1}
