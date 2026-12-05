"""依赖规则：agentkit 只能向下依赖 kernel，且 tool 与 model 之间零依赖。

这类规则靠人记一定会破，所以直接扫源码里的 import 语句。两条被守住的边界：

1. agentkit 不得 import gateway / adapters / modules —— 否则「内核可独立嵌入」
   就不再成立，业务模块一 import 就把整条依赖链拖进来；
2. tool 与 model 互不 import —— 它们只通过 message 里的 ToolCall 交换数据，
   这是 agent 能把两者拼起来的前提。
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Iterator

AGENTKIT_DIR = (
    Path(__file__).resolve().parents[1] / "apexpilot-framework" / "src" / "apexpilot" / "agentkit"
)

#: agentkit 可以向下依赖的兄弟包，多一个都不行。
ALLOWED_APEXPILOT_SUBPACKAGES = frozenset({"kernel"})

#: 明确禁止依赖的方向（架构层面的单向约束）。
FORBIDDEN_SUBPACKAGES = frozenset({"gateway", "adapters", "modules"})


def _iter_imports(path: Path) -> Iterator[tuple[str, int]]:
    """产出 (模块名, 相对层级)；层级 0 表示绝对 import。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, 0
        elif isinstance(node, ast.ImportFrom):
            yield (node.module or ""), node.level


def _violations() -> list[str]:
    problems: list[str] = []
    for path in sorted(AGENTKIT_DIR.glob("*.py")):
        for module, level in _iter_imports(path):
            where = f"{path.name}: {'.' * level}{module}"
            if level > 0:
                # 1 = 同包内；2 = apexpilot.<x>；再往外就越过 agentkit 了
                if level >= 3:
                    problems.append(f"{where} 越出 agentkit 的父包，只允许依赖 kernel")
                elif level == 2 and module.split(".", 1)[0] not in ALLOWED_APEXPILOT_SUBPACKAGES:
                    problems.append(f"{where} 只能依赖 {sorted(ALLOWED_APEXPILOT_SUBPACKAGES)}")
                continue

            top = module.split(".", 1)[0]
            if top == "apexpilot":
                parts = module.split(".")
                subpackage = parts[1] if len(parts) > 1 else ""
                if subpackage in FORBIDDEN_SUBPACKAGES:
                    problems.append(f"{where} 依赖了禁止方向 {subpackage}")
                elif (
                    subpackage
                    and subpackage != "agentkit"
                    and subpackage not in ALLOWED_APEXPILOT_SUBPACKAGES
                ):
                    problems.append(f"{where} 只允许依赖 kernel 或 agentkit 自身")
                continue

            # 第三方库：stdlib 之外的顶层模块一律不允许（嵌入式形态要求零依赖）
            if top not in sys.stdlib_module_names:
                problems.append(f"{where} 引入了第三方依赖 {top}")
    return problems


def test_agentkit_depends_only_on_kernel_and_stdlib() -> None:
    assert _violations() == []


def test_tool_and_model_do_not_import_each_other() -> None:
    pairs = {"tool": "model", "model": "tool"}
    for source, forbidden in pairs.items():
        path = AGENTKIT_DIR / f"{source}.py"
        imported = {module for module, level in _iter_imports(path) if level > 0}
        assert forbidden not in imported, f"{source}.py 不应 import {forbidden}"


def test_agentkit_package_exposes_public_api() -> None:
    import apexpilot.agentkit as agentkit

    assert set(agentkit.__all__) <= set(dir(agentkit))
    # 三个包各自的门面对象必须可见
    for name in ("Message", "ToolSpec", "ModelProvider", "BaseModelProvider"):
        assert hasattr(agentkit, name), f"缺少对外符号 {name}"
