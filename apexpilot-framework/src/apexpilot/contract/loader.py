"""把「一个插件目录」变成「一个可检查的模块对象」。

为什么需要这一层：插件作者手上通常只有源码目录，没有装进环境。契约检查要在
**不安装**的前提下就能跑 —— 装不进去往往是他们第一个想排查的问题，
如果检查本身要求先装好，那就变成了「先有鸡才有蛋」。

副作用只限于临时往 ``sys.path`` 插一项，import 完立刻撤销。
"""

from __future__ import annotations

import contextlib
import importlib
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

__all__ = ("ContractError", "LoadedPlugin", "load_plugin")


class ContractError(Exception):
    """插件加载失败。这类错误是「用户能自己修」的，报错要带可操作信息。"""


@dataclass(frozen=True)
class LoadedPlugin:
    """一个已导入的插件：包名、模块对象、磁盘路径。"""

    package: str
    module: ModuleType
    path: Path


def _purge(package: str) -> None:
    """清掉同名的旧缓存。

    同名包很常见（每个作者都会把插件叫 ``user_profile``）。如果环境里已有一份
    来自别处的同名模块，直接 ``import_module`` 会拿到那一份，检查结果全是别人的 ——
    这种「检查了个寂寞」比报错更难发现。
    """
    for key in [key for key in sys.modules if key == package or key.startswith(f"{package}.")]:
        sys.modules.pop(key, None)


def load_plugin(target: str | Path) -> LoadedPlugin:
    """按目录加载插件包。

    :param target: 插件包目录（含 ``__init__.py``）
    :raises ContractError: 目录不存在、缺 ``__init__.py``、或 import 过程中抛异常
    """
    path = Path(target).expanduser().resolve()

    if not path.exists():
        raise ContractError(f"路径不存在：{path}")
    if not path.is_dir():
        raise ContractError(f"需要一个插件包目录（含 __init__.py），传入的是文件：{path}")
    if not (path / "__init__.py").exists():
        raise ContractError(f"目录里没有 __init__.py，不是 Python 包：{path}")

    package = path.name
    parent = str(path.parent)

    _purge(package)
    importlib.invalidate_caches()
    sys.path.insert(0, parent)
    try:
        module = importlib.import_module(package)
    except Exception as error:  # noqa: BLE001 - 插件代码可能抛任何异常，原文透出更有用
        raise ContractError(
            f"import {package} 失败：{type(error).__name__}: {error}\n"
            f'  排查：手动执行 python -c "import {package}" 复现同一错误'
        ) from error
    finally:
        with contextlib.suppress(ValueError):
            sys.path.remove(parent)

    return LoadedPlugin(package=package, module=module, path=path)
