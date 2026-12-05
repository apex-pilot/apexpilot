"""``apex doctor``：环境自检。

每一项都必须是**可自动化判定**的事实，不做主观评估：

- 装没装对：是在 site-packages 里，还是从仓库源码目录加载的（后者在交付环境里很危险）
- ABI 声明自洽：能解析、保留期审计无问题、支持列表长度符合「保留一个 major」的约定
- 依赖规则有没有被破坏：``kernel`` 目录里出现任何第三方 import 就是 FAIL
- 可选能力是否就绪：``[http]`` extra 装了没

**FAIL 与 WARN 必须分开**：前者表示「跑不了」，后者表示「能跑但有隐患」。
把两者混成一个「有问题」会让退出码失去意义，CI 也就没法据此拦人。
"""

from __future__ import annotations

import ast
import importlib.util
import os
import platform
import sys
from pathlib import Path

from .. import __version__
from ..contract.report import FAIL, OK, WARN, Check, render_report
from ..kernel import SUPPORTED_ABI, SUPPORTED_MAJORS, audit_supported_majors, parse_abi
from . import write

# Check / OK / WARN / FAIL / render_report 从 contract.report 复用：
# doctor 与 contract 输出的是同一种东西，渲染只该有一份实现。

__all__ = ("Check", "collect_checks", "foreign_imports", "run")

#: 保留期约定：宿主同时支持两个 major（当前与上一个）。
EXPECTED_SUPPORTED_MAJORS = 2

#: 自检涉及的环境变量前缀，与 ``Settings.from_env`` 用的一致。
ENV_PREFIX = "APEXPILOT_"


def _module_level_imports(body: list[ast.stmt]) -> list[str]:
    """取模块**顶层**的 import 名字，不进入函数体与类体。

    为什么要区分层级：函数体内的惰性导入（如 ``kernel/app.py`` 里的 fastapi）
    是「可选依赖」的正当写法 —— 没装也不影响 ``import apexpilot.kernel``。
    把它们算成违规，等于逼着内核把可选能力删掉或写成一堆全局变量。

    模块顶层则严格：只要出现第三方名字就是违规，哪怕用 try/except 包着 ——
    包着也只能保证不报错，不能保证「不尝试加载」。
    """
    names: list[str] = []
    for node in body:
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # 相对导入：属于本包
                continue
            names.append(node.module or "")
        elif isinstance(node, (ast.If, ast.Try)):
            # 条件导入与 try/except 仍在模块级，继续往下看
            names.extend(_module_level_imports(node.body))
            names.extend(_module_level_imports(getattr(node, "orelse", [])))
            for handler in getattr(node, "handlers", []):
                names.extend(_module_level_imports(handler.body))
    return names


def foreign_imports(package_dir: Path) -> list[str]:
    """列出 ``package_dir`` 顶层模块里**模块级**出现的非标准库、非本包 import。

    用 AST 而不是正则：``from .abi import ...`` 这种相对导入必须被正确归为「本包」，
    正则很容易把它和 ``from abi import ...`` 混为一谈。

    返回值形如 ``["app.py: fastapi"]``，空列表表示干净。
    """
    stdlib = set(sys.stdlib_module_names)
    found: list[str] = []
    for path in sorted(package_dir.glob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError:  # 语法都不对，那是别的检查该报的事
            continue
        for name in _module_level_imports(tree.body):
            root = name.split(".")[0]
            if not root or root in stdlib or root == "apexpilot":
                continue
            found.append(f"{path.name}: {name}")
    return found


def _check_python() -> Check:
    version = platform.python_version()
    if sys.version_info >= (3, 11):
        return Check("Python 版本", OK, version)
    return Check("Python 版本", FAIL, f"{version}，但本包要求 >= 3.11")


def _check_package() -> Check:
    return Check("包可导入", OK, f"apexpilot {__version__}")


def _check_install_form() -> Check:
    """从源码目录加载意味着「装出来的包」从没被验证过，交付环境里会踩空。"""
    location = Path(__file__).resolve().parent.parent / "__init__.py"
    text = str(location)
    if "site-packages" in text or "dist-packages" in text:
        return Check("安装形态", OK, "已安装到 site-packages")
    return Check("安装形态", WARN, f"从源码目录加载：{text}")


def _check_abi_declaration() -> Check:
    major, minor = SUPPORTED_ABI
    try:
        parse_abi(f"{major}.{minor}")
    except ValueError as error:
        return Check("ABI 声明", FAIL, f"{major}.{minor} 无法解析：{error}")
    return Check("ABI 声明", OK, f"宿主 ABI {major}.{minor}")


def _check_abi_audit() -> Check:
    problems = audit_supported_majors()
    if problems:
        return Check("保留期审计", FAIL, "；".join(problems))
    majors = ", ".join(str(item) for item in SUPPORTED_MAJORS)
    return Check("保留期审计", OK, f"支持的 major：{majors}")


def _check_supported_length() -> Check:
    """``{N, N-1}`` 是本仓库的约定。

    但 major 1 时没有「上一个 major」，所以期望值是 ``min(2, 当前 major)`` ——
    硬要求长度恒为 2，会逼着第一版就凭空宣布一个不存在的旧版本。
    """
    count = len(SUPPORTED_MAJORS)
    current_major = SUPPORTED_ABI[0]
    expected = min(EXPECTED_SUPPORTED_MAJORS, current_major)
    if count == expected:
        return Check("保留期长度", OK, f"{count} 个 major（当前 major {current_major}）")
    return Check(
        "保留期长度",
        FAIL,
        f"应有 {expected} 个 major（当前 major {current_major}），"
        f"实际 {count} 个（{SUPPORTED_MAJORS}）",
    )


def _check_kernel_purity() -> Check:
    kernel_dir = Path(__file__).resolve().parent.parent / "kernel"
    if not kernel_dir.is_dir():
        return Check("kernel 零依赖", WARN, f"找不到 kernel 目录：{kernel_dir}")
    offenders = foreign_imports(kernel_dir)
    if offenders:
        return Check("kernel 零依赖", FAIL, "出现第三方 import：" + "；".join(offenders))
    return Check("kernel 零依赖", OK, "未发现第三方 import")


def _check_optional_http() -> Check:
    ready = importlib.util.find_spec("fastapi") is not None
    if ready:
        return Check("HTTP 能力 [http]", OK, "fastapi 可用")
    return Check(
        "HTTP 能力 [http]",
        WARN,
        "未安装 fastapi，HTTP 接入不可用（pip install '.[http]'）",
    )


def _check_env() -> Check:
    present = sorted(key for key in os.environ if key.startswith(ENV_PREFIX))
    if not present:
        return Check("环境变量", OK, f"未设置 {ENV_PREFIX}*，将使用默认配置")
    return Check("环境变量", OK, "、".join(present))


def _check_cwd_writable() -> Check:
    cwd = Path.cwd()
    if os.access(cwd, os.W_OK):
        return Check("当前目录可写", OK, str(cwd))
    return Check("当前目录可写", WARN, f"不可写：{cwd}（apex init / plugin new 会失败）")


def collect_checks() -> list[Check]:
    """按顺序跑完全部检查。顺序即输出顺序：先看环境，再看契约。"""
    return [
        _check_python(),
        _check_package(),
        _check_install_form(),
        _check_abi_declaration(),
        _check_abi_audit(),
        _check_supported_length(),
        _check_kernel_purity(),
        _check_optional_http(),
        _check_env(),
        _check_cwd_writable(),
    ]


def run(as_json: bool = False) -> int:
    """执行自检。返回进程退出码：有 FAIL 即 1。"""
    return render_report(
        "apex doctor",
        collect_checks(),
        write,
        as_json=as_json,
        warn_hint="无阻塞问题；警告项在交付前建议处理（尤其「安装形态」）。",
    )
