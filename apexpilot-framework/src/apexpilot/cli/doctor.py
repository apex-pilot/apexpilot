"""``apex doctor``：环境自检。

每一项都必须是**可自动化判定**的事实，不做主观评估：

- 装没装对：是在 site-packages 里，还是从仓库源码目录加载的（后者在交付环境里很危险）
- ABI 声明自洽：能解析、保留期审计无问题、支持列表长度符合「保留一个 major」的约定
- 可选能力是否就绪：``[http]`` extra 装了没

**FAIL 与 WARN 必须分开**：前者表示「跑不了」，后者表示「能跑但有隐患」。
把两者混成一个「有问题」会让退出码失去意义，CI 也就没法据此拦人。
"""

from __future__ import annotations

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

__all__ = ("Check", "collect_checks", "run")

#: 保留期约定：宿主同时支持两个 major（当前与上一个）。
EXPECTED_SUPPORTED_MAJORS = 2

#: 自检涉及的环境变量前缀，与 ``Settings.from_env`` 用的一致。
ENV_PREFIX = "APEXPILOT_"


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
