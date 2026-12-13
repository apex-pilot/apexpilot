"""插件代码的静态扫描**引擎**（规则表由调用方给）

作用：用 AST 找出「不该出现的 import / 调用 / 属性访问」，在插件真正执行之前给出
反馈。定位是这个流程的关键 —— 它是 **防手滑 + 防 AI 幻觉**，不是安全边界：
Python 里任何"净化"都能被绕过（``().__class__.__base__.__subclasses__()`` 一行就能
拿回完整能力），真正的边界在执行环境（容器 cap_drop / 客户端进程隔离）。

## 引擎与策略分离

本模块只负责「按给定规则表扫一遍」，禁什么、放什么由 :class:`ScanPolicy` 决定。
那是产品约定（哪些标准库允许插件用、哪些头号要拦、被拒时怎么跟模型解释），
不属于框架 —— 同一个引擎，宿主可以配一套严格策略，别的嵌入方可以配另一套。

## 为什么「未知模块」通常是 error 而不是 warning

真出现这条判断时，调用方的策略多半把未列出的模块当 error：早期实现判成 warning，
理由是「执行环境里没装那些包，跑起来自然 ImportError」——这条假设是错的
（运行镜像预装了 ``httpx``，``urllib.request`` 是标准库永远可用），结果是插件完全
绕开宿主提供的出网通道，域名白名单与内网拦截一起失效。本引擎把判定留给策略，
但 :meth:`ScanPolicy` 的文档里写清了这个取舍。
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping


@dataclass(frozen=True)
class ScanPolicy:
    """一次扫描的规则表。

    Attributes:
        allowed_modules: 明确允许的模块（精确名或根模块名都算命中，例如
            ``urllib.parse`` 与 ``json.decoder``）。
        banned_modules: 明确禁止的模块 → 原因。按精确名与根模块名两级匹配，
            挡住 ``urllib.request`` 这类子模块绕过。
        banned_calls: 禁止调用的函数名 → 原因（``eval`` / ``open`` 这类）。
        banned_attrs: 禁止访问的属性名 → 原因（``__globals__`` 这类逃逸跳板）。
        warn_attrs: 敏感但误伤率高的属性 → 原因（只告警，不阻断）。
        unknown_import_hint: 未授权模块的提示词尾（告诉作者「该用什么替代」）。
        feedback_hint: 回喂给模型时的可用能力清单。
        relative_import_hint: 遇到相对导入时的提示（插件是单文件，SDK 包名由调用方决定）。
    """

    allowed_modules: frozenset[str]
    banned_modules: Mapping[str, str]
    banned_calls: Mapping[str, str]
    banned_attrs: Mapping[str, str]
    warn_attrs: Mapping[str, str]
    unknown_import_hint: str = (
        "只允许白名单内的纯计算/序列化模块；网络请求请改用 ctx.http，"
        "日志用 ctx.log，读写文件/进程/系统调用一律不支持"
    )
    feedback_hint: str = (
        "可用能力：网络请求用 ctx.http.get/post，日志用 ctx.log，"
        "JSON 用标准库 json，时间用 datetime，不要 import 任何其它模块。"
    )
    relative_import_hint: str = (
        "不支持相对导入（插件是单文件；请从插件 SDK 包导入你需要的符号）"
    )


@dataclass
class ScanIssue:
    """一条扫描结果。"""

    line: int
    col: int
    code: str
    message: str
    severity: str = "error"  # error / warning

    def to_dict(self) -> dict[str, Any]:
        return {
            "line": self.line,
            "col": self.col,
            "code": self.code,
            "message": self.message,
            "severity": self.severity,
        }

    def __str__(self) -> str:
        return f"第{self.line}行: {self.message}"


@dataclass
class ScanResult:
    """一次扫描的完整结果。"""

    ok: bool
    issues: list[ScanIssue] = field(default_factory=list)

    @property
    def errors(self) -> list[ScanIssue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def warnings(self) -> list[ScanIssue]:
        return [i for i in self.issues if i.severity == "warning"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "errors": [i.to_dict() for i in self.errors],
            "warnings": [i.to_dict() for i in self.warnings],
        }

    def feedback_for_ai(self, *, hint: str = "") -> str:
        """生成给模型看的可读反馈（用于「生成→扫描→回喂→重写」闭环）。

        文案由调用方以 ``hint`` 给出（通常是 ``policy.feedback_hint``）——
        引擎本身不该知道宿主提供了哪些能力。
        """
        if self.ok and not self.warnings:
            return ""
        lines: list[str] = []
        if self.errors:
            lines.append("代码被静态扫描拒绝，请按要求修改后重新生成：")
            for i in self.errors:
                lines.append(f"- 第 {i.line} 行：{i.message}")
            if hint:
                lines.append("")
                lines.append(hint)
        if self.warnings:
            lines.append("警告（不阻断，但建议修正）：")
            for i in self.warnings:
                lines.append(f"- 第 {i.line} 行：{i.message}")
        return "\n".join(lines)


# ── 检查逻辑 ──────────────────────────────────────────────────────────


def _root_module(name: str) -> str:
    return name.split(".")[0]


def _check_module(name: str, node: ast.AST, issues: list[ScanIssue], policy: ScanPolicy) -> None:
    """检查 import 的模块名。

    判定顺序很关键：

    1. **精确命中白名单**先放行 —— 否则 ``urllib`` 被拉黑后会误伤 ``urllib.parse``
       （只需字符串处理，不碰网络）；
    2. 再查禁用表（含根模块匹配，挡住 ``urllib.request`` 这种子模块绕过）；
    3. 根模块在白名单里也放行（``json.decoder`` 之类）；
    4. 其余一律 error。
    """
    root = _root_module(name)
    line = getattr(node, "lineno", 0)
    col = getattr(node, "col_offset", 0)

    # 1) 精确白名单优先（urllib.parse / io.StringIO 这类子项）
    if name in policy.allowed_modules:
        return

    # 2) 禁用表（精确 + 根模块）
    banned = policy.banned_modules
    if name in banned or root in banned:
        reason = banned.get(name) or banned.get(root, "")
        issues.append(
            ScanIssue(line, col, "banned-import", f"禁止 import {name!r}（{reason}）", "error")
        )
        return

    # 3) 根模块白名单
    if root in policy.allowed_modules:
        return

    issues.append(
        ScanIssue(
            line,
            col,
            "unknown-import",
            f"未授权模块 {name!r}：{policy.unknown_import_hint}",
            "error",
        )
    )


def _check_call(node: ast.Call, issues: list[ScanIssue], policy: ScanPolicy) -> None:
    """检查被调用的函数名。"""
    func = node.func
    banned = policy.banned_calls

    if isinstance(func, ast.Name) and func.id in banned:
        issues.append(
            ScanIssue(
                node.lineno,
                node.col_offset,
                "banned-call",
                f"禁止调用 {func.id}()（{banned[func.id]}）",
                "error",
            )
        )
    elif isinstance(func, ast.Attribute) and func.attr in banned:
        issues.append(
            ScanIssue(
                node.lineno,
                node.col_offset,
                "banned-call",
                f"禁止调用 .{func.attr}()（{banned[func.attr]}）",
                "error",
            )
        )


def _check_attr(node: ast.Attribute, issues: list[ScanIssue], policy: ScanPolicy) -> None:
    """检查属性访问（沙箱逃逸跳板）。"""
    if node.attr in policy.banned_attrs:
        issues.append(
            ScanIssue(
                node.lineno,
                node.col_offset,
                "banned-attr",
                f"禁止访问属性 {node.attr}（{policy.banned_attrs[node.attr]}）",
                "error",
            )
        )
    elif node.attr in policy.warn_attrs:
        issues.append(
            ScanIssue(
                node.lineno,
                node.col_offset,
                "suspicious-attr",
                f"属性 {node.attr} 用于类型自省，确认无误后可忽略",
                "warning",
            )
        )


# ── 对外接口 ──────────────────────────────────────────────────────────


def scan_source(
    source: str, *, policy: ScanPolicy, filename: str = "<plugin>"
) -> ScanResult:
    """扫描源码字符串。

    Args:
        source: 待扫描的源码。
        policy: 规则表。
        filename: 仅用于错误信息（如 ``data/extensions/u1/erp/tool.py``）。

    Returns:
        ScanResult：``ok`` 为 True 表示没有 error 级问题（warning 仍可能保留）。
    """
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        return ScanResult(
            ok=False,
            issues=[
                ScanIssue(
                    exc.lineno or 0,
                    exc.offset or 0,
                    "syntax-error",
                    f"语法错误：{exc.msg}",
                    "error",
                )
            ],
        )

    issues: list[ScanIssue] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _check_module(alias.name, node, issues, policy)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                issues.append(
                    ScanIssue(
                        node.lineno,
                        node.col_offset,
                        "relative-import",
                        policy.relative_import_hint,
                        "error",
                    )
                )
            elif node.module:
                _check_module(node.module, node, issues, policy)
        elif isinstance(node, ast.Call):
            _check_call(node, issues, policy)
        elif isinstance(node, ast.Attribute):
            _check_attr(node, issues, policy)

    has_error = any(i.severity == "error" for i in issues)
    return ScanResult(ok=not has_error, issues=issues)


def scan_file(path: str | Path, *, policy: ScanPolicy) -> ScanResult:
    """扫描单个文件（读不到文件也返回结构化错误，不抛异常）。"""
    p = Path(path)
    try:
        source = p.read_text(encoding="utf-8")
    except OSError as exc:
        return ScanResult(
            ok=False,
            issues=[ScanIssue(0, 0, "io-error", f"读取文件失败：{exc}", "error")],
        )
    return scan_source(source, policy=policy, filename=str(p))


__all__ = ["ScanIssue", "ScanPolicy", "ScanResult", "scan_file", "scan_source"]
