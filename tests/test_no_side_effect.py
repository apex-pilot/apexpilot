"""import 与 ``create_app`` 零副作用：不读 env、不建连接、不建 logger、不写全局。

为什么要有这个文件：旧系统
``server/database/base_manager.py:108`` 在**模块顶层** ``create_async_engine(...)``，
于是“import 即连库”，测试之间靠 import 顺序互相污染，最终出过 drop_all 打在生产库的事故。
新框架用本文件的断言把这条守住：

1. ``import apexpilot.kernel`` 不拉入任何第三方 / DB / 网络模块；
2. import 期不读 ``os.environ``、不建 logger、不动根 logger；
3. ``create_app`` 不建连接、不改 ``os.environ``、不写模块级全局；
4. 内核源码里禁止 ``print(``（stdout 纪律）与模块级第三方 import。

涉及 ``sys.modules`` / 根 logger 的断言一律放**干净子进程**里做，
避免同进程其它测试先 import 过、导致差异测不准。
"""

from __future__ import annotations

import logging
import os
import re
import socket
import sys
from pathlib import Path

import pytest

from apexpilot.kernel import SUPPORTED_ABI, Settings, create_app
from apexpilot.kernel import app as kernel_app
from apexpilot.kernel import context as kernel_context
from apexpilot.kernel import errors as kernel_errors
from apexpilot.kernel import event as kernel_event
from apexpilot.kernel import graph as kernel_graph
from apexpilot.kernel import logging as kernel_logging
from apexpilot.kernel import module as kernel_module
from apexpilot.kernel import policy as kernel_policy
from apexpilot.kernel import settings as kernel_settings
from apexpilot.kernel import storage as kernel_storage
from apexpilot.kernel import trace as kernel_trace

# 从代码常量派生：抬 ABI minor 时不必回来改测试（注意：**不要**把它写进下面那些
# 子进程代码字符串里——子进程没有这个变量，会直接 NameError）
_HOST_ABI = f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}"

SRC_DIR = Path(__file__).resolve().parents[1] / "apexpilot-framework" / "src"
KERNEL_DIR = SRC_DIR / "apexpilot" / "kernel"

#: 禁止出现在 import 链上的模块（第三方 / DB / 网络 / Web 框架）
FORBIDDEN_THIRD_PARTY = (
    "fastapi",
    "uvicorn",
    "starlette",
    "pydantic",
    "sqlalchemy",
    "sqlite3",
    "aiosqlite",
    "asyncpg",
    "psycopg",
    "pymysql",
    "redis",
    "httpx",
    "aiohttp",
    "requests",
    "urllib3",
    "langchain",
    "openai",
    "anthropic",
)

KERNEL_MODULES = (
    kernel_app,
    kernel_context,
    kernel_errors,
    kernel_event,
    kernel_graph,
    kernel_logging,
    kernel_module,
    kernel_policy,
    kernel_settings,
    kernel_storage,
    kernel_trace,
)


# -------------------------------------------------------------- 干净子进程验证
def test_import_kernel_pulls_no_third_party(run_py) -> None:
    """干净进程里 ``import apexpilot.kernel`` 后不应出现第三方 / DB / 网络模块。"""
    code = f"""
import sys
import apexpilot.kernel  # noqa: F401
banned = {FORBIDDEN_THIRD_PARTY!r}
loaded = sorted({{name.split('.')[0] for name in sys.modules}} & set(banned))
sys.stderr.write('LOADED=' + repr(loaded))
raise SystemExit(1 if loaded else 0)
"""
    proc = run_py(code)
    assert proc.returncode == 0, f"import 拉入了禁用模块：{proc.stderr}\n{proc.stdout}"


def test_import_kernel_does_not_read_environment(run_py) -> None:
    """import 期不读 ``os.environ``（用探针记录每一次 get/getitem）。"""
    code = """
import os


class SpyEnv(dict):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.reads = []

    def get(self, key, default=None):
        self.reads.append(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self.reads.append(key)
        return super().__getitem__(key)


spy = SpyEnv(os.environ)
os.environ = spy
import apexpilot.kernel  # noqa: F401
import apexpilot.kernel.app  # noqa: F401
import apexpilot.kernel.settings  # noqa: F401
sys_reads = list(spy.reads)
import sys
sys.stderr.write('READS=' + repr(sys_reads))
raise SystemExit(1 if sys_reads else 0)
"""
    proc = run_py(code)
    assert proc.returncode == 0, f"import 期读取了环境变量：{proc.stderr}\n{proc.stdout}"


def test_import_kernel_does_not_configure_root_logger(run_py) -> None:
    """import 期不**配置**日志：根 logger 不变，新建的 logger 也全是默认态。

    只拦「配置」不拦「创建」，有两条理由：

    1. 标准库 ``asyncio``（连带 ``concurrent`` / ``concurrent.futures``）在 import 期自己
       就 ``getLogger(__name__)``，而 kernel 的 ``PeriodicTask`` / ``CancellationToken``
       本就依赖 asyncio——这部分不可能靠改我们的代码消除；
    2. 模块级 ``logger = logging.getLogger(__name__)`` 是本包既有惯例（agentkit 三处如此），
       它只创建 Logger 对象，不挂 handler、不动级别，对宿主零影响。

    真正的风险在 import 期的 ``basicConfig`` / ``addHandler`` / ``setLevel``：那会让宿主
    应用的日志重复输出、级别被覆盖（``get_logger`` 里那段“宿主已配置就沿用”的分支正是为
    此存在）。所以断言落在「根 logger 不变」+「新 logger 无 handler / 无 filter / 级别
    NOTSET」，比数 logger 个数更贴近要防的事。
    """
    code = """
import logging
root = logging.getLogger()
before = (len(root.handlers), root.level)
before_names = set(logging.Logger.manager.loggerDict)
import apexpilot.kernel  # noqa: F401
import apexpilot.kernel.app  # noqa: F401
after = (len(root.handlers), root.level)

created = sorted(set(logging.Logger.manager.loggerDict) - before_names)
configured = []
for name in created:
    obj = logging.Logger.manager.loggerDict[name]
    if isinstance(obj, logging.PlaceHolder):
        continue
    if obj.handlers or obj.filters or obj.level != logging.NOTSET:
        configured.append((name, len(obj.handlers), len(obj.filters), obj.level))

import sys
sys.stderr.write(
    f'ROOT_BEFORE={before} ROOT_AFTER={after} CREATED={created} CONFIGURED={configured}'
)
raise SystemExit(1 if (before != after or configured) else 0)
"""
    proc = run_py(code)
    assert proc.returncode == 0, (
        f"import 期配置了日志（根 logger 被改或新 logger 非默认态）：{proc.stderr}\n{proc.stdout}"
    )


# -------------------------------------------------------------- 源码扫描
def test_kernel_source_has_no_top_level_third_party_import() -> None:
    """源码扫描：``grep -E '^(import|from) (...) '`` 在 kernel 下应为空。"""
    pattern = re.compile(
        r"^(?:import|from)\s+(" + "|".join(map(re.escape, FORBIDDEN_THIRD_PARTY)) + r")\b"
    )
    offenders: list[str] = []
    for path in sorted(KERNEL_DIR.glob("*.py")):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if pattern.match(line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert offenders == [], "kernel 顶层出现第三方 import：\n" + "\n".join(offenders)


def test_kernel_source_has_no_print_calls() -> None:
    """源码目录下禁止 ``print(``：一律走 logger，不污染宿主 stdout。"""
    offenders: list[str] = []
    for path in sorted((SRC_DIR / "apexpilot").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if re.search(r"(?<![\w.])print\(", line):
                offenders.append(f"{path.relative_to(SRC_DIR)}:{lineno}: {stripped}")
    assert offenders == [], "src 下出现 print(：\n" + "\n".join(offenders)


# -------------------------------------------------- 无模块级可变状态
def test_no_module_level_mutable_state() -> None:
    """kernel 模块顶层不允许 dict/list/set 之类可变全局。"""
    mutable_types = (dict, list, set, bytearray)
    offenders: list[str] = []
    for module in KERNEL_MODULES:
        for name, value in vars(module).items():
            if name.startswith("__"):
                continue
            if isinstance(value, mutable_types):
                offenders.append(f"{module.__name__}.{name} = {type(value).__name__}")
    assert offenders == [], "kernel 出现模块级可变状态：\n" + "\n".join(offenders)


def test_no_suspicious_global_names() -> None:
    """禁止 ``_app`` / ``_registry`` / ``_ctx`` 这类“藏在模块里的单例”。"""
    banned = re.compile(r"^_(app|apps|registry|ctx|context|current|instance|singleton)s?$")
    offenders: list[str] = []
    for module in KERNEL_MODULES:
        for name in vars(module):
            if banned.match(name):
                offenders.append(f"{module.__name__}.{name}")
    assert offenders == [], "出现疑似模块级单例：\n" + "\n".join(offenders)


def test_appcontext_has_no_class_level_mutable_state() -> None:
    """``AppContext`` / 容器类不得有 class 级可变属性（隔离必须靠实例属性）。"""
    mutable_types = (dict, list, set, bytearray)
    targets = (
        kernel_context.AppContext,
        kernel_context.EventBus,
        kernel_context.ToolRegistry,
        kernel_context.TaskQueue,
        kernel_context.Policy,
    )
    offenders: list[str] = []
    for cls in targets:
        for name, value in vars(cls).items():
            if name.startswith("__"):
                continue
            if isinstance(value, mutable_types):
                offenders.append(f"{cls.__name__}.{name} = {type(value).__name__}")
    assert offenders == [], "出现 class 级可变状态：\n" + "\n".join(offenders)


# -------------------------------------------------------- create_app 无副作用（进程内）
def _settings(app_name: str, **overrides: object) -> Settings:
    kwargs: dict[str, object] = {
        "app_name": app_name,
        "env": "test",
        "debug": False,
        "log_level": "INFO",
        "abi_version": _HOST_ABI,
    }
    kwargs.update(overrides)
    return Settings(**kwargs)  # type: ignore[arg-type]


def test_create_app_opens_no_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    """``create_app`` 不建任何 socket / 连接。"""

    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("create_app 不应建立任何网络连接")

    monkeypatch.setattr(socket, "socket", _boom)
    monkeypatch.setattr(socket, "create_connection", _boom)
    monkeypatch.setattr(socket, "create_server", _boom)

    app = create_app(_settings("no-conn"))
    assert app.ctx.app_id
    assert app.is_started is False  # 只构建对象图，不启动


def test_create_app_does_not_import_db_modules() -> None:
    """``create_app(use_http=False)`` 不拉入 DB / 网络模块（相对基线测增量）。"""
    banned = {"sqlalchemy", "aiosqlite", "asyncpg", "psycopg", "pymysql", "redis", "httpx"}
    before = set(sys.modules)
    create_app(_settings("no-db"), use_http=False)
    added = {name.split(".")[0] for name in (set(sys.modules) - before)}
    assert added & banned == set(), f"create_app 拉入了 DB/网络模块：{sorted(added & banned)}"


def test_create_app_does_not_touch_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """``create_app`` 不读也不写 ``os.environ``（settings 一律显式传入）。"""
    monkeypatch.setenv("APEXPILOT_APP_NAME", "from-env-should-be-ignored")
    monkeypatch.setenv("APEXPILOT_ENV", "prod")
    snapshot = dict(os.environ)

    app = create_app(_settings("explicit-name"), use_http=False)

    assert dict(os.environ) == snapshot, "create_app 改动了 os.environ"
    assert app.ctx.settings.app_name == "explicit-name"
    assert app.ctx.settings.env == "test"  # 没被 APEXPILOT_ENV=prod 污染


def test_create_app_does_not_touch_root_logger() -> None:
    """import 期不修改根 logger 配置（宿主负责进程级日志）。"""
    root = logging.getLogger()
    before_handlers = tuple(root.handlers)
    before_level = root.level

    app = create_app(_settings("no-root-log"))

    assert tuple(root.handlers) == before_handlers, "create_app 往根 logger 加了 handler"
    assert root.level == before_level, "create_app 改了根 logger 的 level"
    assert app.ctx.logger is not None


def test_create_app_leaves_no_module_globals() -> None:
    """``create_app`` 不得把实例写回任何模块级变量。"""
    mutable_types = (dict, list, set, bytearray)
    before = {
        (module.__name__, name): id(value)
        for module in KERNEL_MODULES
        for name, value in vars(module).items()
        if not name.startswith("__")
    }

    a = create_app(_settings("leak-a"), use_http=False)
    b = create_app(_settings("leak-b"), use_http=False)

    for module in KERNEL_MODULES:
        for name, value in vars(module).items():
            if name.startswith("__"):
                continue
            assert not isinstance(value, mutable_types), f"{module.__name__}.{name} 变成可变全局"
            assert value is not a, "create_app 把 App 实例挂到了模块变量"
            assert value is not b, "create_app 把 App 实例挂到了模块变量"
    assert before == {
        (module.__name__, name): id(value)
        for module in KERNEL_MODULES
        for name, value in vars(module).items()
        if not name.startswith("__")
    }


def test_kernel_has_no_business_layer_import() -> None:
    """kernel 不得 import agentkit / gateway / adapters / modules。"""
    forbidden = (
        "apexpilot.agentkit",
        "apexpilot.gateway",
        "apexpilot.adapters",
        "apexpilot.modules",
    )
    pattern = re.compile(r"^\s*(?:from|import)\s+(" + "|".join(map(re.escape, forbidden)) + r")\b")
    offenders: list[str] = []
    for path in sorted(KERNEL_DIR.glob("*.py")):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if pattern.match(line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert offenders == [], "kernel 依赖了上层业务包：\n" + "\n".join(offenders)
