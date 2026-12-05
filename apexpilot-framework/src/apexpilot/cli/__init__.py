"""``apex`` 命令行入口。

三条设计约束：

1. **只用标准库**（argparse）——「内核零第三方依赖」这条同样适用于 CLI，
   装完包就应该有 `apex` 可用，不该为了敲一条命令再装一层框架。
2. **输出走 :func:`write`**，不经 ``print``：库代码一律不直接写 stdout，
   CLI 走同一条通道，调用方才能重定向、测试才能捕获。
3. **顶层 ``apexpilot`` 不 import 本模块**，`import apexpilot` 仍然零副作用。

子命令：

- ``version``  版本与宿主 ABI 概要
- ``doctor``   环境自检（装没装对、ABI 是否自洽、依赖规则有没有被破坏）
- ``init``     生成一个立刻能跑的最小项目
- ``plugin new`` 插件脚手架（manifest + 装配入口）
- ``contract`` 检查插件是否符合框架契约（第三方交付前自查用）
"""

from __future__ import annotations

import argparse
import platform
import sys
from typing import Callable, Sequence

from .. import __version__
from ..kernel import SUPPORTED_ABI, SUPPORTED_MAJORS

__all__ = ("main", "write", "write_err")


def write(text: str = "") -> None:
    """写一行到标准输出。"""
    sys.stdout.write(text + "\n")


def write_err(text: str = "") -> None:
    """写一行到标准错误。"""
    sys.stderr.write(text + "\n")


def _run_version(_args: argparse.Namespace) -> int:
    major, minor = SUPPORTED_ABI
    write(f"apexpilot-framework {__version__}")
    write(f"宿主 ABI       {major}.{minor}")
    write(f"支持的 major   {', '.join(str(item) for item in SUPPORTED_MAJORS)}")
    write(f"Python         {platform.python_version()}")
    return 0


def _run_doctor(args: argparse.Namespace) -> int:
    from . import doctor

    return doctor.run(as_json=bool(getattr(args, "json", False)))


def _run_init(args: argparse.Namespace) -> int:
    from . import scaffold

    return scaffold.init_project(
        directory=args.directory,
        force=bool(args.force),
    )


def _run_contract(args: argparse.Namespace) -> int:
    from ..contract import run as run_contract

    return run_contract(args.target, write, as_json=bool(args.json))


def _run_plugin_new(args: argparse.Namespace) -> int:
    from . import scaffold

    return scaffold.new_plugin(
        name=args.name,
        directory=args.directory,
        force=bool(args.force),
        with_tests=not bool(args.no_tests),
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="apex",
        description="ApexPilot Framework 命令行",
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    sub.add_parser("version", help="打印版本与宿主 ABI").set_defaults(handler=_run_version)

    doctor = sub.add_parser("doctor", help="环境自检")
    doctor.add_argument("--json", action="store_true", help="以 JSON 输出，便于 CI 解析")
    doctor.set_defaults(handler=_run_doctor)

    init = sub.add_parser("init", help="生成一个最小可跑项目")
    init.add_argument("directory", nargs="?", default=".", help="目标目录，默认当前目录")
    init.add_argument("--force", action="store_true", help="覆盖已存在的文件")
    init.set_defaults(handler=_run_init)

    contract = sub.add_parser("contract", help="检查插件是否符合框架契约")
    contract.add_argument(
        "target",
        nargs="?",
        default=".",
        help="插件包目录（含 __init__.py），默认当前目录",
    )
    contract.add_argument("--json", action="store_true", help="以 JSON 输出，便于 CI 解析")
    contract.set_defaults(handler=_run_contract)

    plugin = sub.add_parser("plugin", help="插件相关命令")
    plugin_sub = plugin.add_subparsers(dest="plugin_command", metavar="<action>")
    new = plugin_sub.add_parser("new", help="新建一个插件脚手架")
    new.add_argument("name", help="插件名，同时作为模块 id")
    new.add_argument("--dir", dest="directory", default=".", help="生成到哪个目录下，默认当前目录")
    new.add_argument("--force", action="store_true", help="覆盖已存在的文件")
    new.add_argument(
        "--no-tests",
        action="store_true",
        help="不生成 tests/ 目录（默认生成，内容与 apex contract 一致）",
    )
    new.set_defaults(handler=_run_plugin_new)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """命令行主入口，返回进程退出码。"""
    parser = _build_parser()
    args = parser.parse_args(argv)

    handler: Callable[[argparse.Namespace], int] | None = getattr(args, "handler", None)
    if handler is None:
        # `apex` 裸调用、或 `apex plugin` 不带动作：打印帮助并以 0 退出，
        # 因为「查用法」不是错误；但缺子命令本身要能看出该敲什么。
        parser.print_help()
        return 0

    return handler(args)
