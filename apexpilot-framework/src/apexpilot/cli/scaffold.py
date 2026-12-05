"""``apex init`` 与 ``apex plugin new``：把「从零到能跑」压成一条命令。

两条原则：

1. **生成的东西必须立刻能跑**。`init` 出来的项目不联网、不要 Key，
   敲 `python app.py` 就能看到一次完整对话 + 一次工具调用 —— 骨架跑不起来，
   等于让使用者在第一天就开始debug脚手架。
2. **不覆盖已有文件**，除非显式 ``--force``。脚手架最怕的情况是把人家写了一半的代码冲掉。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from ..kernel import SUPPORTED_ABI
from . import write

__all__ = ("init_project", "new_plugin")

#: 插件名同时作为包名与模块 id，因此限定为 Python 标识符形态。
_PLUGIN_NAME = re.compile(r"^[a-z][a-z0-9_]*$")

#: 生成物里的 ABI 占位符：取当前宿主 ABI，避免脚手架一出生就落后。
_ABI_PLACEHOLDER = "__ABI__"
_NAME_PLACEHOLDER = "__NAME__"


def _abi_text() -> str:
    major, minor = SUPPORTED_ABI
    return f"{major}.{minor}"


def _write_file(path: Path, content: str, *, force: bool) -> bool:
    """写文件。已存在且未 ``force`` 时返回 ``False``（跳过，不覆盖）。"""
    if path.exists() and not force:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return True


def _report(target: Path, files: dict[str, str], skipped: list[str]) -> None:
    write(f"已生成到 {target}")
    for name in files:
        marker = "跳过（已存在）" if name in skipped else "写入        "
        write(f"  {marker}  {name}")
    if skipped:
        write()
        write("跳过的文件已存在；确实要覆盖请加 --force。")


# ---------------------------------------------------------------- init

_APP_TEMPLATE = '''"""ApexPilot 最小可跑示例：一次对话 + 一次工具调用。

不联网、不需要 API Key —— 先用固定脚本的假模型把链路跑通，
换成真实供应商时只替换 provider，其余代码不动。

跑起来：

    python app.py
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any, AsyncIterator, Sequence

from apexpilot.agentkit import (
    Agent,
    AgentLimits,
    BaseModelProvider,
    Message,
    ModelCapabilities,
    ModelChunk,
    ToolCall,
    register_tools,
    tool,
)
from apexpilot.kernel import Settings, create_app


@tool(id="module:demo.echo")
def echo(text: str) -> dict[str, Any]:
    """原样回显输入。"""
    return {"echo": text}


class EchoProvider(BaseModelProvider):
    """固定脚本的假模型：第一轮要求调工具，看到工具结果后收尾。"""

    @property
    def model_id(self) -> str:
        return "demo:echo"

    @property
    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities(supports_tools=True)

    async def _astream(
        self,
        messages: Sequence[Any],
        *,
        tools: Sequence[Any] = (),
        **options: Any,
    ) -> AsyncIterator[ModelChunk]:
        answered = any(
            getattr(getattr(item, "role", None), "value", "") == "tool" for item in messages
        )
        if answered:
            yield ModelChunk(delta_text="已回显。", finish_reason="stop")
            return
        yield ModelChunk(
            delta_tool_calls=(
                ToolCall(id="c1", name="module_demo__echo", arguments={"text": "hello"}),
            ),
            finish_reason="tool_calls",
        )


async def main() -> None:
    app = create_app(Settings(app_name="demo", env="dev"))
    app.startup()
    register_tools(app.ctx.tool_registry, [echo])

    agent = Agent(
        name="demo",
        instructions="你是示例助手，需要信息时调用工具。",
        model=EchoProvider(),
        tools=(echo,),
        limits=AgentLimits(max_steps=4),
    )
    result = await agent.run([Message.user("hello")])
    sys.stdout.write(
        f"回答：{result.message.text}"
        f"（{result.steps} 步，工具调用 {len(result.tool_results)} 次）\\n"
    )
    app.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
'''

_APP_README = """# 我的 ApexPilot 应用

由 `apex init` 生成，宿主 ABI `__ABI__`。

## 跑起来

```bash
python app.py
```

不需要 API Key：`EchoProvider` 是固定脚本的假模型，用来先确认「应用能起、对话能走、
工具能被调用」这三件事。接真实供应商时，另写一个 `ModelProvider` 实现即可，
`app.py` 其余部分不用改。

## 加一个工具

```python
@tool(id="module:demo.my_tool")
def my_tool(query: str) -> dict:
    \"\"\"一句话说明这个工具做什么。\"\"\"
    return {"result": query}
```

工具 id 必须形如 `module:<模块>.<工具>`（命名空间 + 点 + 名称），否则登记时会被拒。
做完把函数加进 `Agent(tools=(...))` 与 `register_tools(...)`。

## 检查环境

```bash
apex doctor
```
"""

_GITIGNORE = """__pycache__/
*.py[cod]
.venv/
.pytest_cache/
.ruff_cache/
"""


def init_project(directory: str, force: bool = False) -> int:
    """在当前/指定目录生成一个最小可跑项目。"""
    target = Path(directory).expanduser().resolve()
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        write(f"✗ 无法创建目录 {target}：{error}")
        return 1

    abi = _abi_text()
    files = {
        "app.py": _APP_TEMPLATE,
        "README.md": _APP_README.replace(_ABI_PLACEHOLDER, abi),
        ".gitignore": _GITIGNORE,
    }

    skipped: list[str] = []
    for file_name, body in files.items():
        if not _write_file(target / file_name, body, force=force):
            skipped.append(file_name)
    _report(target, files, skipped)

    write()
    write("下一步：")
    # 就在当前目录生成时不必再提示 cd，多一行废话反而让人怀疑自己敲错了
    if target != Path.cwd():
        write(f"  cd {directory}")
    write(f"  {Path(sys.executable).name} app.py")
    return 0


# ---------------------------------------------------------------- plugin new

_PLUGIN_INIT = '''"""__NAME__ 插件。

对外只需要这三样，契约检查（apex contract）也按它们验收：

- MANIFEST：模块自描述，登记与 ABI 兼容判定都读它
- register：装配入口，把 manifest 与工具装进 app
- TOOLS：本模块提供的 ToolSpec，供宿主与自检读取工具描述
"""

from .manifest import MANIFEST
from .plugin import TOOLS, register

__all__ = ("MANIFEST", "TOOLS", "register")
'''

_PLUGIN_MANIFEST = '''"""模块自描述。

``abi`` 与 ``version`` 是两条独立的轴：前者只在宿主接口变更时改，后者随便涨。
写错 abi 会在登记与启动期被拒 —— 这是有意的，宁可在启动时失败，不要跑到一半才发现。
"""

from apexpilot.kernel import ModuleManifest

MANIFEST = ModuleManifest(
    id="__NAME__",
    version="0.1.0",
    abi="__ABI__",
    description="__NAME__ 插件",
    enabled_by_default=False,
)
'''

_PLUGIN_ENTRY = '''"""装配入口：登记 manifest，注册工具。

使用方只需要：

    from __NAME__ import register
    register(app)
"""

from __future__ import annotations

from typing import Any

from apexpilot.agentkit import register_tools, tool
from apexpilot.kernel import App

from .manifest import MANIFEST


@tool(id=f"module:{MANIFEST.id}.echo")
def echo(text: str) -> dict[str, Any]:
    """原样回显输入。"""
    return {"echo": text}


TOOLS = (echo,)


def register(app: App) -> None:
    """把本模块装进 app：先登记 manifest（依赖解析要用），再登记工具。"""
    app.ctx.modules.register(MANIFEST)
    register_tools(app.ctx.tool_registry, TOOLS)
'''

_PLUGIN_TESTS = '''"""__NAME__ 插件自检。

在插件目录的上一级执行：

    pytest __NAME__/tests -q

第一条测试跑的就是 ``apex contract`` 的同一套判定 —— 本地绿灯基本等于
「交出去之后也能装上」。改完代码先跑它，比等集成阶段发现问题便宜得多。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

# 让 `import __NAME__` 生效：测试文件在 <包>/tests/ 下，包根是它的上一级
_PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(_PACKAGE_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(_PACKAGE_ROOT.parent))

from apexpilot.contract import run  # noqa: E402 - 必须先改好 sys.path


def test_contract_is_green() -> None:
    """契约检查必须通过：这是插件被宿主接受的底线。"""
    lines: list[str] = []
    code = run(_PACKAGE_ROOT, lines.append)
    assert code == 0, "\\n".join(lines)


def test_echo_tool_returns_input() -> None:
    """工具的 happy path：证明 schema 与函数实现没脱节。"""
    from __NAME__ import TOOLS

    spec = TOOLS[0]
    result = asyncio.run(spec.ainvoke({"text": "hi"}))
    assert result.ok, result.error
    assert result.value == {"echo": "hi"}


def test_tool_rejects_bad_arguments() -> None:
    """坏参数必须在工具层被挡住，不能进到业务函数里。"""
    from __NAME__ import TOOLS

    spec = TOOLS[0]
    result = asyncio.run(spec.ainvoke({"text": 123}))
    assert not result.ok
'''

_PLUGIN_GITIGNORE = """__pycache__/
*.py[cod]
.pytest_cache/
.ruff_cache/
"""

_PLUGIN_README = """# __NAME__

ApexPilot 插件，声明的宿主 ABI 为 `__ABI__`。

## 用起来

```python
from __NAME__ import register

register(app)   # 登记 manifest + 注册工具
```

## 加一个工具

在 `plugin.py` 里写：

```python
@tool(id=f"module:{MANIFEST.id}.my_tool")
def my_tool(query: str) -> dict:
    \"\"\"一句话说明它做什么。\"\"\"
    return {"result": query}
```

再把函数加进 `TOOLS`。工具 id 必须形如 `module:<模块>.<工具>`，
否则登记时会被拒 —— 这是为了防止不同插件之间静默抢同名工具。

## 自检

```bash
apex doctor
```
"""


def new_plugin(
    name: str,
    directory: str = ".",
    force: bool = False,
    with_tests: bool = True,
) -> int:
    """在 ``directory`` 下生成 ``<name>/`` 插件脚手架。

    ``with_tests`` 默认开启：生成的测试跑的是 ``apex contract`` 的同一套判定，
    作者改完代码敲一次 pytest 就知道自己有没有破坏契约。
    """
    if not _PLUGIN_NAME.match(name):
        write(f"✗ 插件名 {name!r} 不合法：只允许小写字母开头，由小写字母、数字、下划线组成")
        write("  它同时会作为 Python 包名与模块 id，例如 user_profile")
        return 2

    parent = Path(directory).expanduser().resolve()
    target = parent / name
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        write(f"✗ 无法创建目录 {target}：{error}")
        return 1

    abi = _abi_text()
    files = {
        "__init__.py": _PLUGIN_INIT.replace(_NAME_PLACEHOLDER, name),
        "manifest.py": _PLUGIN_MANIFEST.replace(_NAME_PLACEHOLDER, name).replace(
            _ABI_PLACEHOLDER, abi
        ),
        "plugin.py": _PLUGIN_ENTRY.replace(_NAME_PLACEHOLDER, name),
        "README.md": _PLUGIN_README.replace(_NAME_PLACEHOLDER, name).replace(_ABI_PLACEHOLDER, abi),
        ".gitignore": _PLUGIN_GITIGNORE,
    }
    if with_tests:
        files["tests/test_plugin.py"] = _PLUGIN_TESTS.replace(_NAME_PLACEHOLDER, name)

    skipped: list[str] = []
    for file_name, body in files.items():
        if not _write_file(target / file_name, body, force=force):
            skipped.append(file_name)
    _report(target, files, skipped)

    write()
    write("下一步：")
    write(f"  apex contract ./{name}          # 契约检查，全绿才算合规")
    if with_tests:
        write(f"  pytest {name}/tests -q          # 同一套判定的本地版")
    write(f"  from {name} import register")
    write("  register(app)")
    return 0
