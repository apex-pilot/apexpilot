"""子进程沙箱的执行入口。**只由** :class:`SubprocessSandbox` 用 ``python -m`` 拉起。

两条纪律，与 ``gateway/mcp/stdio.py`` 完全一致：

1. **stdout 只放协议**。工具里的一次 ``print`` 调用、某个库自带的日志处理器都会把协议流打坏，
   而症状是「宿主随机解析失败」，极难定位。所以入口第一件事是把 ``sys.stdout``
   换到 stderr，协议写事先 dup 出来的原始 fd。
2. **先上限制再 import**。import 阶段就会执行模块顶层代码，限制上晚了等于没上。
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import os
import sys
from typing import Any

__all__ = ("main",)

_LIMIT_NAMES = {
    "cpu_seconds": "RLIMIT_CPU",
    "memory_bytes": "RLIMIT_AS",
    "max_file_bytes": "RLIMIT_FSIZE",
    "max_processes": "RLIMIT_NPROC",
}


def _apply_limits(limits: dict[str, Any]) -> list[str]:
    """按 POSIX 设上限，返回**实际设上了**的项名。

    设不上不报错：平台差异是既成事实（macOS 的 RLIMIT_AS 根本设不了），宿主侧
    已经通过 ``capabilities()`` 声明过，这里再拦只会让工具白跑一趟。
    """
    try:
        import resource
    except ImportError:  # pragma: no cover - 非 POSIX 平台
        return []

    applied: list[str] = []
    for key, rlimit_name in _LIMIT_NAMES.items():
        raw = limits.get(key)
        if raw is None:
            continue
        rlimit = getattr(resource, rlimit_name, None)
        if rlimit is None:
            continue
        value = int(raw)
        try:
            resource.setrlimit(rlimit, (value, value))
            applied.append(key)
        except (ValueError, OSError):
            # 平台不支持（macOS 的 RLIMIT_AS）或硬上限不够：静默跳过，由宿主报告
            continue
    return applied


def _resolve(path: str) -> Any:
    """``pkg.mod:qualname`` → 可调用对象。"""
    module_name, _, qualname = path.partition(":")
    if not module_name or not qualname:
        raise ValueError(f"非法的工具路径：{path!r}（应为 pkg.mod:qualname）")
    target: Any = importlib.import_module(module_name)
    for part in qualname.split("."):
        target = getattr(target, part)
    return target


def _callable_of(target: Any) -> Any:
    """模块属性多半是被 ``@tool`` 装饰过的 ``ToolSpec``，取回里面的原始函数。

    不用 ``isinstance(target, ToolSpec)`` 判断：runner 是子进程入口，多 import 一个
    模块就多一点启动开销；鸭子类型足够（ToolSpec 自己没有 ``__call__``）。
    """
    inner = getattr(target, "fn", None)
    if callable(inner) and not callable(target):
        return inner
    return target


def _to_jsonable(value: Any) -> Any:
    """工具返回值必须能跨进程回来。序列化不了就退回字符串，不抛。"""
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return str(value)


def main() -> int:
    """读一条请求、执行、写一条响应。返回进程退出码。"""
    protocol_fd = os.dup(sys.stdout.fileno())
    # 之后任何 print / logging 都去 stderr，协议流只剩我们自己的写
    sys.stdout = sys.stderr

    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError as exc:
        _write(protocol_fd, {"ok": False, "error": f"请求不是合法 JSON：{exc}"})
        return 2

    # 限制先上，再 import：模块顶层代码也是工具执行的一部分
    _apply_limits(payload.get("limits") or {})

    try:
        fn = _callable_of(_resolve(str(payload.get("tool") or "")))
        arguments = payload.get("arguments") or {}
        value = fn(**arguments) if isinstance(arguments, dict) else fn()
        if inspect.isawaitable(value):
            value = asyncio.run(value)
    except BaseException as exc:  # noqa: BLE001 - 子进程要活着把错误送回去
        _write(
            protocol_fd,
            {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
        )
        return 1

    _write(protocol_fd, {"ok": True, "value": _to_jsonable(value)})
    return 0


def _write(fd: int, payload: dict[str, Any]) -> None:
    data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8") + b"\n"
    with os.fdopen(fd, "wb", closefd=False) as handle:
        handle.write(data)
        handle.flush()


if __name__ == "__main__":  # pragma: no cover - 子进程入口
    raise SystemExit(main())
