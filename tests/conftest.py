"""测试夹具。

两件事：

1. 未做 editable install 时，把包内 ``src`` 目录加进 ``sys.path``，
   让 ``import apexpilot.kernel`` 直接可用（pytest 的 ``pythonpath`` ini 已覆盖常态，
   这里只是双保险）。
2. 提供 Settings 工厂与“干净子进程跑一段代码”的辅助器——副作用测试必须在**没有
   被其他测试污染**的进程里断言，否则 ``sys.modules`` / 根 logger 的差异测不准。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

import pytest

SRC_DIR = Path(__file__).resolve().parents[1] / "apexpilot-framework" / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


@pytest.fixture()
def make_settings() -> Callable[..., Any]:
    """构造一份合法的 Settings（测试要变异哪个字段就传哪个）。"""
    from apexpilot.kernel import SUPPORTED_ABI, Settings

    # 从常量派生而不是写死 "1.0"：抬 ABI minor 时 fixture 若还停在旧值，
    # 一堆与 ABI 无关的测试会集体挂在「配置与常量不一致」上，看不出真实原因
    host_abi = f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}"

    def _make(app_name: str = "app-a", **overrides: Any) -> Any:
        kwargs: dict[str, Any] = {
            "app_name": app_name,
            "env": "test",
            "debug": False,
            "log_level": "INFO",
            "abi_version": host_abi,
        }
        kwargs.update(overrides)
        return Settings(**kwargs)

    return _make


@pytest.fixture()
def run_py() -> Callable[..., subprocess.CompletedProcess[str]]:
    """在干净子进程中执行一段 Python 代码（只给 PYTHONPATH，不带父进程的环境变量）。"""

    def _run(
        code: str, *, extra_env: Optional[Mapping[str, str]] = None
    ) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(SRC_DIR),
            # 免得宿主的 PYTHON* 开关影响被测进程（例如 PYTHONWARNINGS / PYTHONSTARTUP）
            "PYTHONIOENCODING": "utf-8",
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
            check=False,
        )

    return _run
