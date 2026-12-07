"""文档里的代码能不能跑——把这件事放进 CI。

背景：`sdk/docs` 下 42 个文档、上百段 ```python 片段。靠人工复核守不住，
而且真的漏过（沙箱一节曾写着不存在的 ``registry.get()``，插件一节曾把九步预检写成八步）。

分四类检查，都不需要 API key：

1. **import 可执行**：文档里每条 ``from apexpilot...`` 都真导一遍；
2. **API 契约存在**：文档点名的方法/参数必须真的在（防止再写 ``registry.get()`` 这种）；
3. **内部链接有效**：``](xxx.md)`` 指的文件必须存在（防止章节改名后链接失效）；
4. **无陈旧文件名**：已改名的旧文件名不许再出现。

刻意不做的事：不执行文档里的完整片段。大多数片段依赖前文的变量（``agent`` / ``provider``），
硬跑会造出一堆假夹具，反而把「片段可粘」这件事测成「片段能在我编的上下文里跑」。
片段级验证交给 ``test_tutorial_acceptance.py`` 和 ``test_ops_assistant.py``。
"""

from __future__ import annotations

import importlib
import inspect
import re
from pathlib import Path

import pytest

DOCS = Path(__file__).resolve().parents[2] / "docs"
#: SDK 文档与 SDK 代码同一个目录：`sdk/docs/`（不在 `docs/sdk/`）。
SDK_DOCS = Path(__file__).resolve().parents[2] / "sdk" / "docs"
REPO_ROOT = DOCS.parent

#: 文档里点名、且我们承诺长期稳定的 API。改这里等于改对读者的承诺。
CONTRACTS: dict[str, dict[str, tuple[str, ...]]] = {
    "apexpilot.agentkit.sandbox": {
        "SandboxRegistry": ("register", "resolve", "names"),
        "Limits": ("cpu_seconds", "wall_seconds", "memory_bytes", "max_output_bytes"),
    },
    "apexpilot.kernel": {
        "ModuleManifest": ("id", "version", "abi", "requires", "provides", "mcp"),
        "PluginLoader": ("load", "load_all", "load_entry_points", "loaded"),
    },
    "apexpilot.agentkit.model": {
        "Usage": ("input_tokens", "output_tokens"),
        "ModelChunk": ("delta_text", "finish_reason"),
    },
    "apexpilot.gateway.model": {
        "ModelGateway": ("ainvoke", "astream", "route", "provider_for", "quota_state"),
        "ModelRoute": ("name", "provider", "requires_scope"),
        "QuotaGrant": ("limits",),
        "QuotaLimit": ("name", "tokens", "window_seconds"),
    },
    "apexpilot.agentkit.mcp": {
        "MCPClient": ("start", "close", "list_tools", "call_tool", "name"),
    },
    "apexpilot.agentkit.replay": {
        "TapeProvider": ("model_id",),
        "DeterminismPolicy": ("ignore", "normalizers", "float_tolerance"),
    },
    "apexpilot.modules.schedule": {
        "ScheduleService": ("register_handler", "add", "restore", "handlers"),
    },
}

#: 文档点名过的函数签名（参数名必须在）。参数名错了，读者照抄就报 TypeError。
SIGNATURES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("apexpilot.adapters.http", "create_asgi_app", ("router", "auth", "public_paths")),
    ("apexpilot.gateway.auth", "RateLimit", ("capacity", "refill_per_second")),
    ("apexpilot.gateway.auth", "HmacTokenVerifier", ("secret", "leeway", "clock")),
    ("apexpilot.gateway.auth", "Claims", ("subject_id", "tenant_id", "scopes")),
    ("apexpilot.agentkit", "MemoryPolicy", ("max_history_messages", "summarize")),
    ("apexpilot.agentkit", "recall_relevant", ("history", "query", "top_k", "min_score")),
    ("apexpilot.agentkit", "AgentLimits", ("max_steps", "max_parallel_tools")),
    ("apexpilot.modules.knowledge", "KnowledgeBase", ("embeddings", "vectors", "chunks")),
    ("apexpilot.adapters.session", "PooledSessionProvider", ("factory", "max_size")),
    ("apexpilot.gateway.model", "QuotaExceededError", ("retry_after",)),
)

#: 枚举成员：文档按这些值讲行为（第 10/11/12/13/15 章各一）。
ENUM_MEMBERS: tuple[tuple[str, str, frozenset[str]], ...] = (
    ("apexpilot.agentkit.approval", "ApprovalMode", frozenset({"any", "all", "quorum"})),
    ("apexpilot.agentkit.approval", "TimeoutAction", frozenset({"approve", "reject", "expire"})),
    ("apexpilot.agentkit.approval", "RejectAction", frozenset({"abort", "retry"})),
    ("apexpilot.kernel.scheduler", "MisfirePolicy", frozenset({"skip", "all"})),
    (
        "apexpilot.agentkit.sandbox",
        "IsolationLevel",
        frozenset({"inprocess", "process", "container", "microvm"}),
    ),
    ("apexpilot.agentkit.replay", "TapeMode", frozenset({"record", "replay", "auto"})),
    (
        "apexpilot.kernel.plugin",
        "PluginStage",
        frozenset(
            {
                "import",
                "contract",
                "manifest",
                "abi",
                "duplicate",
                "namespace",
                "dependency",
                "register",
                "verify",
            }
        ),
    ),
)

#: 章节改过名，旧名字不许再出现在任何文档里。
STALE_FILENAMES = ("13-protocols.md", "16-testing.md", "17-production.md")


# --------------------------------------------------------------------------- 工具


def _markdown_files() -> list[Path]:
    """所有要守的文档：docs/ 全部 + sdk/docs/ 全部 + 仓库根 README。

    `sdk/docs/` 必须一起扫：SDK 文档搬进 `sdk/` 后仍然是最该守的那批
    （tutorial 17 章 + quickstart + api 42 页），漏掉它等于把守门砍掉一半。
    """
    files = sorted(DOCS.rglob("*.md")) + sorted(SDK_DOCS.rglob("*.md"))
    root_readme = REPO_ROOT / "README.md"
    return ([root_readme] + files) if root_readme.exists() else files


def _rel(path: Path) -> str:
    """报错里显示仓库相对路径。

    不能对 `DOCS` 求相对路径：根 README 与 `sdk/docs/**` 都不在 `docs/` 下，
    一旦真的报错，`relative_to` 会先抛 ValueError，把真正的失败信息盖掉。
    """
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:  # pragma: no cover - 文档不在仓库内才会走到
        return str(path)


def _python_blocks(text: str) -> list[tuple[int, str]]:
    """抽出所有 ```python 代码块，返回 (起始行号, 代码)。"""
    blocks: list[tuple[int, str]] = []
    in_block = False
    start = 0
    buf: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not in_block and stripped.startswith("```python"):
            in_block, start, buf = True, lineno + 1, []
            continue
        if in_block and stripped == "```":
            blocks.append((start, "\n".join(buf)))
            in_block = False
            continue
        if in_block:
            buf.append(line)
    return blocks


def _imports(code: str, first_lineno: int) -> list[tuple[int, str]]:
    """抽出 import 语句，处理括号跨行。

    跨行拼接必须保留换行：拼成单行后，行内注释会把右括号吞掉，
    ``from x import (\n    A,  # 注释\n)`` 会被解析成括号未闭合。
    """
    found: list[tuple[int, str]] = []
    lines = code.splitlines()
    index = 0
    while index < len(lines):
        raw = lines[index].strip()
        if raw.startswith(("from apexpilot", "import apexpilot")) and not raw.startswith("#"):
            statement = raw
            while statement.count("(") > statement.count(")") and index + 1 < len(lines):
                index += 1
                statement += "\n" + lines[index].strip()
            found.append((first_lineno + index, statement))
        index += 1
    return found


# --------------------------------------------------------------------------- 1 import


def test_every_documented_import_resolves() -> None:
    """文档里出现的每一条 apexpilot import 都必须真能导。"""
    failures: list[str] = []
    total = 0
    for path in _markdown_files():
        for block_lineno, code in _python_blocks(path.read_text(encoding="utf-8")):
            for lineno, statement in _imports(code, block_lineno):
                total += 1
                try:
                    exec(statement, {})  # noqa: S102 - 文档自己的 import，无条件可信
                except Exception as exc:  # noqa: BLE001 - 任何失败都是文档失真
                    rel = _rel(path)
                    failures.append(
                        f"{rel}:{lineno}  {statement}\n      {type(exc).__name__}: {exc}"
                    )

    assert total > 200, f"只扫到 {total} 条 import，提取逻辑可能坏了"
    assert not failures, "文档里有导不进来的 import：\n" + "\n".join(failures)


# --------------------------------------------------------------------------- 2 契约


def _has_member(obj: object, name: str) -> bool:
    """成员是否可用：普通属性、dataclass 字段、或构造参数都算。

    只查 ``hasattr`` 会误判无默认值的 dataclass 字段（它们在实例上，不在类上）。
    """
    if hasattr(obj, name):
        return True
    if name in getattr(obj, "__dataclass_fields__", {}):
        return True
    try:
        return name in inspect.signature(obj).parameters
    except (TypeError, ValueError):  # pragma: no cover - 极少数对象没有签名
        return False


@pytest.mark.parametrize(
    ("module", "symbol", "attrs"),
    [
        (module, symbol, attrs)
        for module, symbols in CONTRACTS.items()
        for symbol, attrs in symbols.items()
    ],
)
def test_documented_api_contract(module: str, symbol: str, attrs: tuple[str, ...]) -> None:
    """文档点名的属性/方法必须真的存在。"""
    obj = getattr(importlib.import_module(module), symbol)
    missing = [name for name in attrs if not _has_member(obj, name)]
    assert not missing, f"{module}.{symbol} 缺少文档点名的成员：{missing}"


@pytest.mark.parametrize(("module", "symbol", "params"), SIGNATURES)
def test_documented_signature(module: str, symbol: str, params: tuple[str, ...]) -> None:
    """文档写的参数名必须对得上——参数名错了，读者照抄就是 TypeError。"""
    obj = getattr(importlib.import_module(module), symbol)
    actual = set(inspect.signature(obj).parameters)
    missing = [name for name in params if name not in actual]
    assert not missing, f"{module}.{symbol} 缺少文档点名的参数 {missing}；实际 {sorted(actual)}"


@pytest.mark.parametrize(("module", "symbol", "members"), ENUM_MEMBERS)
def test_documented_enum_members(module: str, symbol: str, members: frozenset[str]) -> None:
    """枚举取值是文档讲行为的依据，多一个少一个都算失真。"""
    obj = getattr(importlib.import_module(module), symbol)
    actual = frozenset(item.value for item in obj)
    assert actual == members, (
        f"{module}.{symbol} 取值变了：文档说 {sorted(members)}，实际 {sorted(actual)}"
    )


# --------------------------------------------------------------------------- 3 链接


def _blank_code(text: str) -> str:
    """把代码块与行内代码替换成等长空白（保留换行，行号不变）。

    链接检查必须跳过代码：文档里可能正写着 ``[label](example.md)`` 当示例，
    那是讲解用的字面量，不是真链接。
    """

    def blank(match: re.Match[str]) -> str:
        return re.sub(r"[^\n]", " ", match.group(0))

    text = re.sub(r"```.*?```", blank, text, flags=re.S)
    return re.sub(r"`[^`\n]*`", blank, text)


def test_doc_internal_links_resolve() -> None:
    """所有 ``](xxx.md)`` 相对链接都要指向存在的文件（代码里的示例除外）。"""
    failures: list[str] = []
    total = 0
    pattern = re.compile(r"\]\(([^)#\s]+?\.md)(?:#[^)]*)?\)")
    for path in _markdown_files():
        text = path.read_text(encoding="utf-8")
        scanned = _blank_code(text)
        for match in pattern.finditer(scanned):
            target = match.group(1)
            if target.startswith(("http://", "https://")):
                continue
            total += 1
            if not (path.parent / target).resolve().exists():
                line = text[: match.start()].count("\n") + 1
                failures.append(f"{_rel(path)}:{line} -> {target}")

    assert total > 30, f"只扫到 {total} 条链接，提取逻辑可能坏了"
    assert not failures, "失效的文档链接：\n" + "\n".join(failures)


def test_no_stale_filenames_in_docs() -> None:
    """章节改过名，旧名字不许再出现（它曾是 3 处失效链接的来源）。"""
    offenders: list[str] = []
    for path in _markdown_files():
        text = path.read_text(encoding="utf-8")
        for stale in STALE_FILENAMES:
            if stale in text:
                offenders.append(f"{_rel(path)} 含 {stale}")
    assert not offenders, "文档里还有陈旧文件名：\n" + "\n".join(offenders)


# --------------------------------------------------------------------------- 4 黑名单

#: 曾经写错、已修正的 API 用法。这类错误 import 检查和契约检查都抓不到
#: （``registry.get(...)`` 语法完全合法、import 也不涉及它，只有真调用才炸），
#: 所以逐条钉住。每修一个「看起来对、其实不存在」的 API，就往这里加一行。
FORBIDDEN_SNIPPETS: tuple[tuple[str, str], ...] = (
    # 粒度必须足够细：``registry.get(`` 会误伤 ``ctx.tool_registry.get(...)``（那是真方法），
    # ``max_turns`` 会误伤 supervisor 的「最大轮数」（另一个正当概念）。只钉子串。
    ("sandbox=registry.get(", "SandboxRegistry 没有 get()，用 resolve(name)"),
    (
        "from apexpilot.agentkit.model import MemoryPolicy",
        "MemoryPolicy 从 apexpilot.agentkit 导入",
    ),
    ("from apexpilot.agentkit.engine import NodeDecl", "NodeDecl 在 apexpilot.kernel"),
    # 关键词而非完整调用：文档里多行写法会让「MemoryPolicy(max_turns」这类模式匹配不到
    ("max_turns=", "MemoryPolicy 的参数是 max_history_messages"),
    ("summarize_after=", "MemoryPolicy 的参数是 summarize_threshold"),
    (
        "add_tools(",
        "插件装配用 ctx.modules.register(MANIFEST) + register_tools(ctx.tool_registry, TOOLS)",
    ),
    ("IdempotencyKey", "幂等装饰器叫 idempotent"),
)


def test_no_known_wrong_api_usage() -> None:
    """已知错误的 API 用法不许复发。

    黑名单不是「禁止这些词」，而是「这些写法我们亲手验证过是错的」。
    它们语法合法、import 也能过，只有真调用时才 TypeError——正是人工复核最容易放过的类型。
    """
    offenders: list[str] = []
    for path in _markdown_files():
        text = path.read_text(encoding="utf-8")
        for snippet, hint in FORBIDDEN_SNIPPETS:
            if snippet in text:
                offenders.append(f"{_rel(path)} 出现 {snippet!r} —— {hint}")
    assert not offenders, "文档里复发了已知错误的 API 用法：\n" + "\n".join(offenders)


# --------------------------------------------------------------------------- 能力清单守门

#: 能力清单「定位」列里的通用词，不参与匹配（每项能力都带这些目录名）。
_MATRIX_STOPWORDS = frozenset(
    {"gateway", "adapters", "agentkit", "modules", "kernel", "tests", "apexpilot", "http"}
)


def _compact(text: str) -> str:
    """去掉一切非字母数字并小写——``dev-token`` / ``dev_token`` / ``devToken`` 归一到同形。"""
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _matrix_available_items() -> list[tuple[str, str]]:
    """能力清单「一、可用」里的条目：``[(中文名, 定位)]``。

    「定位」列可能有多段反引号（``connector.deliver``<br>``connector.ingest``），
    不能只匹配一个 ``\\`...\\``` ——那样这类行会被整行漏掉，而它们恰恰是最需要守的。
    """
    text = (SDK_DOCS / "能力清单.md").read_text(encoding="utf-8")
    section = text.split("## 一、可用", 1)[1].split("## 二、", 1)[0]
    items: list[tuple[str, str]] = []
    for name, raw in re.findall(r"\| \*\*(.+?)\*\* \| (.+?) \|", section):
        parts = re.findall(r"`([^`]+)`", raw)
        items.append((name, " ".join(parts) if parts else raw))
    return items


def _entry_identifiers(loc: str) -> set[str]:
    """从「定位」列取主标识符：``gateway/ratelimit`` → ``ratelimit``。"""
    out: set[str] = set()
    for part in loc.replace("<br>", " ").replace("`", " ").split():
        for piece in part.split("/"):
            key = _compact(piece.replace(".py", "").split(".")[-1])
            if len(key) >= 3 and key not in _MATRIX_STOPWORDS:
                out.add(key)
    return out


def _doc_evidence_text() -> str:
    """除能力清单自身之外的文档正文。

    **不能拿清单当自己的证据**：它的「定位」列就写着 `connector.deliver`，
    一起算进 haystack 的话，任何定位字符串都自动命中——守门等于没守。
    """
    matrix = (SDK_DOCS / "能力清单.md").resolve()
    return _compact(
        "\n".join(p.read_text(encoding="utf-8") for p in _markdown_files() if p.resolve() != matrix)
    )


def test_capability_matrix_items_have_doc_entry() -> None:
    """能力清单标了「可用」，教程或 API 文档里就必须能找到入口。

    背景（2026-12 审查）：`连接器` 在能力清单里是可用项，但 tutorial 与 api
    一次都没提——使用者会以为没这个功能。清单说「有」而文档找不到，比写错更糟，
    因为没人会去怀疑清单。这条守的是这种脱节。

    判据取「至少一个标识符出现」：一个功能往往有多个入口名
    （`connector` / `deliver` / `ingest`），文档只写其一也算有路。
    """
    items = _matrix_available_items()
    assert len(items) >= 30, f"只解析到 {len(items)} 项，能力清单的格式可能变了"

    haystack = _doc_evidence_text()

    missing = [
        f"{name} [{loc}]"
        for name, loc in items
        if not any(key in haystack for key in _entry_identifiers(loc))
    ]
    assert not missing, (
        "这些能力在清单里标为「可用」，但文档（不含清单自身）找不到任何入口——"
        "要么补教程 / API 文档，要么把它移到「计划中」：\n  " + "\n  ".join(missing)
    )
