"""检查结果的共用表示与终端渲染。

``apex doctor``（自检本机环境）与 ``apex contract``（检查第三方插件）产出的是同一种东西：
一组「名字 + 状态 + 事实」。渲染只该有一份实现 —— 否则两边输出风格迟早分叉，
用户就得学两套读法。

状态三分：``ok`` / ``warn`` / ``fail``。**warn 与 fail 必须分开**：前者是「能跑但有隐患」，
后者是「跑不了」。混成一个「有问题」，退出码就失去意义，CI 也没法据此拦人。
"""

from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass
from typing import Callable

__all__ = (
    "FAIL",
    "OK",
    "WARN",
    "Check",
    "display_width",
    "pad",
    "render_report",
    "status_label",
)

OK = "ok"
WARN = "warn"
FAIL = "fail"

_STATUS_LABELS = {OK: "ok", WARN: "warn", FAIL: "fail"}


def status_label(status: str) -> str:
    return _STATUS_LABELS.get(status, status)


@dataclass(frozen=True)
class Check:
    """一项检查的结果。``detail`` 要说清事实是什么，别只说「通过」。"""

    name: str
    status: str
    detail: str

    @property
    def failed(self) -> bool:
        return self.status == FAIL


def display_width(text: str) -> int:
    """终端显示宽度：中日韩字符占两列。

    按字符数 ``ljust`` 会让中英文混排的列歪掉，歪了就得凑近看，等于白做。
    """
    return sum(2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1 for ch in text)


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))


def summarize(checks: list[Check]) -> dict[str, int]:
    counts = {OK: 0, WARN: 0, FAIL: 0}
    for check in checks:
        counts[check.status] = counts.get(check.status, 0) + 1
    return counts


def render_report(
    title: str,
    checks: list[Check],
    write: Callable[[str], None],
    *,
    as_json: bool = False,
    warn_hint: str | None = None,
) -> int:
    """渲染结果并返回退出码：有 fail 即 1。"""
    if as_json:
        payload = {
            "checks": [
                {"name": item.name, "status": item.status, "detail": item.detail} for item in checks
            ],
            "summary": summarize(checks),
        }
        write(json.dumps(payload, ensure_ascii=False, indent=2))
        return 1 if any(item.failed for item in checks) else 0

    write(f"{title} · {len(checks)} 项检查")
    write("")
    width = max((display_width(item.name) for item in checks), default=0)
    for item in checks:
        write(f"  [{status_label(item.status)}]  {pad(item.name, width)}  {item.detail}")

    counts = summarize(checks)
    write("")
    write(f"{counts[OK]} 项通过，{counts[WARN]} 项警告，{counts[FAIL]} 项失败")

    if counts[FAIL]:
        write("")
        write("有失败项，按上面的 detail 逐条处理后重跑。")
        return 1
    if counts[WARN] and warn_hint:
        write("")
        write(warn_hint)
    return 0
