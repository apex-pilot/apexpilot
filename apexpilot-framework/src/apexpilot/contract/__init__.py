"""插件契约检查包。

给第三方插件作者的「交给我们之前自己先跑一遍」：装一个包、敲一条命令，
就知道自己的插件符不符合契约。

    apex contract ./user_profile

为什么不要求作者装进环境再检查：装不进去往往正是他们第一个要排查的问题，
如果检查本身要求先装好，那就成了「先有鸡才有蛋」。所以这里直接按目录 import。

规矩只有一条是硬性的：**判据必须写在报错里**。作者不该为了知道自己哪里不合规
而去读框架源码。
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from .checks import collect
from .loader import ContractError, LoadedPlugin, load_plugin
from .report import FAIL, OK, WARN, Check, render_report

__all__ = (
    "FAIL",
    "OK",
    "WARN",
    "Check",
    "ContractError",
    "LoadedPlugin",
    "collect",
    "load_plugin",
    "run",
)


def run(
    target: str | Path,
    write: Callable[[str], None],
    *,
    as_json: bool = False,
) -> int:
    """检查一个插件目录，返回进程退出码：有 fail 即 1。"""
    try:
        plugin = load_plugin(target)
    except ContractError as error:
        return render_report(
            "apex contract",
            [Check("加载插件", FAIL, str(error))],
            write,
            as_json=as_json,
        )

    checks = collect(plugin)
    return render_report(
        "apex contract",
        checks,
        write,
        as_json=as_json,
        warn_hint="没有失败项。警告项不影响加载，但交付前建议逐条看一眼。",
    )
