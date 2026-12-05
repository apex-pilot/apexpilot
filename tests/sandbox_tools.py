"""给 ``test_sandbox.py`` 用的**模块级**工具。

单独一个文件不是洁癖：``SubprocessSandbox`` 要把工具按 ``module:qualname`` 在另一个
进程里重新 import，而测试文件里的嵌套函数搬不过去。这些函数放在模块顶层，才能同时
验证「可跨进程」与「不可跨进程」两条路径。

另外注意这里用 ``sys.stdout.write`` 而不是 ``print``：ruff 的 T20 禁止测试代码写
stdout，而本文件恰好需要往 stdout 写点东西，用来验证沙箱子进程的协议流不被污染。
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys

from apexpilot.agentkit.tool import tool

#: 并发计数的模块级状态。只在 InProcessSandbox 的测试里用（同进程才看得到）。
_ACTIVE = {"now": 0, "peak": 0}

#: 孙进程的命令行标记，测试用 ``pgrep -f`` 检查它是否被一起回收。
GRANDCHILD_MARK = "apex-sandbox-grandchild-probe"


def reset_active() -> None:
    """重置并发峰值计数（测试之间互不影响）。"""
    _ACTIVE["now"] = 0
    _ACTIVE["peak"] = 0


@tool(id="module:sandbox.add", description="两数相加")
def add(a: int, b: int) -> dict[str, int]:
    """相加。

    Args:
        a: 第一个数
        b: 第二个数
    """
    return {"sum": a + b}


@tool(id="module:sandbox.boom", description="总是抛异常，用来验证失败回传")
def boom() -> dict[str, str]:
    """故意失败。"""
    raise ValueError("故意失败：后端不可用")


@tool(id="module:sandbox.shout", description="往 stdout 写脏数据，再正常返回")
def shout(text: str) -> dict[str, str]:
    """污染 stdout。

    Args:
        text: 要回显的文本
    """
    sys.stdout.write("这行是工具写给 stdout 的脏数据\n")
    sys.stdout.flush()
    return {"echo": text}


@tool(id="module:sandbox.write_file", description="在进程当前目录写一个文件")
def write_file(name: str) -> dict[str, str]:
    """写文件到 cwd。

    Args:
        name: 文件名
    """
    with open(name, "w", encoding="utf-8") as handle:
        handle.write("sandbox write test\n")
    return {"cwd": os.getcwd(), "name": name}


@tool(id="module:sandbox.env_secret", description="读一个只应存在于宿主的环境变量")
def env_secret() -> dict[str, str | None]:
    """读指定环境变量。"""
    return {"secret": os.environ.get("APEX_SANDBOX_SECRET")}


@tool(id="module:sandbox.sleep_for", description="睡指定秒数")
async def sleep_for(seconds: float) -> dict[str, float]:
    """睡眠。

    Args:
        seconds: 秒数
    """
    await asyncio.sleep(seconds)
    return {"slept": seconds}


@tool(id="module:sandbox.big", description="返回指定大小的字符串")
def big(size: int) -> dict[str, str]:
    """返回大 payload。

    Args:
        size: 字符数
    """
    return {"data": "x" * size}


@tool(id="module:sandbox.spin", description="无限循环，用来验证 CPU 上限")
def spin() -> dict[str, bool]:
    """死循环。"""
    while True:  # 就是要把 CPU 烧掉
        pass


@tool(id="module:sandbox.spawn_grandchild", description="起一个孙进程然后睡着")
def spawn_grandchild(seconds: float) -> dict[str, bool]:
    """起孙进程并睡眠，用于验证超时会连孙进程一起回收。

    Args:
        seconds: 睡眠秒数
    """
    subprocess.Popen(  # 测试代码，命令行是常量
        [sys.executable, "-c", "import time; time.sleep(120)", GRANDCHILD_MARK],
        start_new_session=False,
    )
    import time

    time.sleep(seconds)
    return {"started": True}


@tool(id="module:sandbox.track", description="记录并发峰值")
async def track(delay: float = 0.05) -> dict[str, int]:
    """记录同时执行的峰值。

    Args:
        delay: 模拟耗时
    """
    _ACTIVE["now"] += 1
    _ACTIVE["peak"] = max(_ACTIVE["peak"], _ACTIVE["now"])
    try:
        await asyncio.sleep(delay)
    finally:
        _ACTIVE["now"] -= 1
    return {"peak": _ACTIVE["peak"]}
