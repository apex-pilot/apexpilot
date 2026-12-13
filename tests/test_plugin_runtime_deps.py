"""``apexpilot.plugin`` 的依赖纪律：只允许标准库 + agentkit / kernel

插件运行时会被下发到**客户端本机**执行，那里只有内置 Python（依赖是 ``mcp`` /
``pycryptodome`` 那几个），没有 pydantic / httpx / fastapi。任何三方 import 都会
让插件在用户机器上加载失败，而宿主这边完全看不出来。

同理也不允许向上依赖 gateway / adapters / modules —— 那些是宿主侧的东西，
一旦被拖进来，插件运行时就再也做不到「一个包拎走就能跑」。
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Iterator

PLUGIN_DIR = (
    Path(__file__).resolve().parents[1]
    / "apexpilot-framework"
    / "src"
    / "apexpilot"
    / "plugin"
)

#: 允许依赖的兄弟包（向下依赖，与 agentkit 的规则一致）。
ALLOWED_APEXPILOT_SUBPACKAGES = frozenset({"agentkit", "kernel"})

#: 允许的第三方例外：``httpx`` 是延迟 import（只有 ``ctx.http`` 真的发请求时才需要），
#: 不用网络的插件在没有它的环境里也能加载 —— 这正是客户端内置 Python 的现状。
ALLOWED_THIRD_PARTY = frozenset({"httpx"})


def _iter_imports(path: Path) -> Iterator[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, 0
        elif isinstance(node, ast.ImportFrom):
            yield (node.module or ""), node.level


def _violations() -> list[str]:
    problems: list[str] = []
    for path in sorted(PLUGIN_DIR.glob("*.py")):
        for module, level in _iter_imports(path):
            where = f"{path.name}: {'.' * level}{module}"
            if level > 0:
                if level >= 3:
                    problems.append(f"{where} 越出 apexpilot 包，只允许依赖 agentkit / kernel")
                elif level == 2 and module.split(".", 1)[0] not in ALLOWED_APEXPILOT_SUBPACKAGES:
                    problems.append(
                        f"{where} 只能依赖 {sorted(ALLOWED_APEXPILOT_SUBPACKAGES)}"
                    )
                continue

            top = module.split(".", 1)[0]
            if top == "apexpilot":
                sub = module.split(".")[1] if "." in module else ""
                if sub and sub != "plugin" and sub not in ALLOWED_APEXPILOT_SUBPACKAGES:
                    problems.append(f"{where} 只允许依赖 agentkit / kernel / plugin 自身")
                continue
            if top not in sys.stdlib_module_names and top not in ALLOWED_THIRD_PARTY:
                problems.append(f"{where} 引入了第三方依赖 {top}")
    return problems


def test_plugin_runtime_depends_only_on_stdlib_and_lower_layers() -> None:
    assert _violations() == []
