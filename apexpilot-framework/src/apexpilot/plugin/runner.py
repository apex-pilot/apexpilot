"""插件执行入口 —— 在一个独立进程里加载 ``tool.py`` 并调用某个工具

协议：
    调用方: python -m <sdk>.runner <plugin_dir> <tool_name> '<json_args>' '<json_ctx>'
    进程内: 加载 plugin_dir/tool.py → 取 @tool 函数 → 注入 Ctx → 调用
          → stdout 打印一行哨兵结果：__EXT_RESULT__{json}

为什么用 stdout 而不是 IPC：执行环境是一次性的（短命容器 / 一次性子进程），
跑完即销毁，无状态残留。日志走 stderr（调用方原样带回，便于排查），
结果走 stdout 的哨兵行。
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any

from .context import Ctx

RESULT_SENTINEL = "__EXT_RESULT__"

# 调用方把密钥写成 0600 临时文件，只把路径放进环境变量。
# 为什么不用命令行参数 / 环境变量值本身：``ps aux`` 能看到 argv，
# ``/proc/<pid>/environ`` 能读 env —— 两者都会把明文 API Key 暴露给同机的
# 任何进程。只读临时文件 + 进程退出即删，是这几条路里最干净的。
SECRETS_PATH = "/run/secrets.json"


def _load_secrets() -> dict[str, str]:
    """读取密钥文件；读不到就返回空字典（插件降级运行）。

    两条来源，按优先级：

    1. ``APEXPILOT_EXT_SECRETS`` 环境变量指向的文件 —— 客户端本机执行时用。
       调用方把明文写进一个 0600 临时文件，只把**路径**放进 env。
    2. ``/run/secrets.json`` —— 容器内由 docker 以只读方式挂载（服务端执行）。
    """
    candidate = str(os.getenv("APEXPILOT_EXT_SECRETS") or "").strip()
    paths = [Path(candidate)] if candidate else []
    paths.append(Path(SECRETS_PATH))
    for path in paths:
        try:
            if not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                continue
            return {str(k): str(v) for k, v in data.items()}
        except Exception:  # noqa: BLE001 - 密钥读取失败不得让插件整体崩溃
            continue
    return {}


def _emit(payload: dict[str, Any]) -> None:
    """把结果写到 stdout 的哨兵行（唯一合法输出通道）。"""
    sys.stdout.write(RESULT_SENTINEL + json.dumps(payload, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def _load_module(plugin_dir: Path):
    """按文件路径加载插件入口，模块名带哈希避免与调用方同名模块串。"""
    entry = plugin_dir / "tool.py"
    if not entry.is_file():
        raise FileNotFoundError(f"插件入口不存在: {entry}")
    module_name = f"user_ext_{abs(hash(str(plugin_dir.resolve()))) & 0xFFFFF}"
    spec = importlib.util.spec_from_file_location(module_name, entry)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载插件模块: {entry}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _build_ctx(ctx_payload: dict[str, Any]) -> Ctx:
    # 安全默认：调用方没传白名单时设为 []（全禁），而不是 None（不限制）。
    # 宁可让插件报「域名不在白名单」，也不能因为它少传一个字段就放了全量出网。
    raw_hosts = ctx_payload.get("allowed_hosts")
    if isinstance(raw_hosts, list):
        allowed_hosts: list[str] | None = [str(h) for h in raw_hosts if str(h or "").strip()]
    else:
        allowed_hosts = []

    return Ctx(
        user_id=ctx_payload.get("user_id", ""),
        plugin_id=ctx_payload.get("plugin_id", ""),
        call_id=ctx_payload.get("call_id", ""),
        http_timeout=float(ctx_payload.get("http_timeout", 20.0)),
        allow_private_network=bool(ctx_payload.get("allow_private_network", False)),
        secrets=_load_secrets(),
        allowed_hosts=allowed_hosts,
    )


async def _run(
    plugin_dir: Path, tool_name: str, args: dict[str, Any], ctx_payload: dict[str, Any]
) -> Any:
    module = _load_module(plugin_dir)

    # 优先用装饰器注册表，其次按名字找模块属性（兼容 .py 里没写 @tool 的存量写法）
    registry = getattr(module, "TOOL_REGISTRY", None)
    tool_def = registry.get(tool_name) if isinstance(registry, dict) else None
    fn = tool_def.fn if tool_def is not None else getattr(module, tool_name, None)
    if not callable(fn):
        raise AttributeError(f"插件里找不到工具: {tool_name}")

    # 第一个参数是 ctx 时自动注入
    sig = inspect.signature(fn)
    params = list(sig.parameters.values())
    if params and params[0].name == "ctx":
        args = {"ctx": _build_ctx(ctx_payload), **args}

    result = fn(**args)
    if inspect.isawaitable(result):
        result = await result
    return result


def main(argv: list[str]) -> int:
    if len(argv) < 4:
        _emit(
            {"ok": False, "error": "用法: runner <plugin_dir> <tool_name> <json_args> [json_ctx]"}
        )
        return 2

    plugin_dir = Path(argv[1])
    tool_name = argv[2]
    try:
        args = json.loads(argv[3]) if argv[3].strip() else {}
    except json.JSONDecodeError as exc:
        _emit({"ok": False, "error": f"参数不是合法 JSON: {exc}"})
        return 2

    ctx_payload: dict[str, Any] = {}
    if len(argv) >= 5 and argv[4].strip():
        try:
            ctx_payload = json.loads(argv[4])
        except json.JSONDecodeError:
            ctx_payload = {}

    try:
        result = asyncio.run(_run(plugin_dir, tool_name, args, ctx_payload))
        _emit({"ok": True, "result": result})
        return 0
    except Exception as exc:  # noqa: BLE001 - 任何异常都要结构化回传
        tb = traceback.format_exc()
        sys.stderr.write(tb)
        _emit({"ok": False, "error": f"{type(exc).__name__}: {exc}", "traceback": tb[-4000:]})
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))


__all__ = ["RESULT_SENTINEL", "SECRETS_PATH", "main"]
