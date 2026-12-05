"""Supervisor 的状态摘要：内部键（`__` 前缀）不进提示词。

这条约定原先只以字面量 `startswith("__")` 的形式散在 `_preview` 里——没有常量、没有
测试、也没有文档。它决定了「哪些键算框架内部记账」：写错方向都有代价，要么把
`__steps` 这类数字喂给模型（模型会照着编），要么把宿主的业务键静默丢掉。
"""

from __future__ import annotations

from apexpilot.modules.app.supervisor import _preview


def test_preview_drops_internal_keys() -> None:
    state = {"query": "退款", "__steps": 3, "__visits": {"a": 1}}

    text = _preview(state)

    assert "退款" in text
    assert "__steps" not in text
    assert "__visits" not in text


def test_preview_keeps_keys_that_merely_contain_underscores() -> None:
    """只过滤**前缀**：中间或结尾带下划线的业务键必须原样保留。"""
    state = {"a__b": 1, "steps_": 2}

    text = _preview(state)

    assert "a__b" in text
    assert "steps_" in text
