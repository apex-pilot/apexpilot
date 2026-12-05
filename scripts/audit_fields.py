#!/usr/bin/env python
"""字段级审计：找出「声明了但没人读」的字段，以及「语义藏在命名约定里」的分派点。

**为什么要有这个脚本**：R9（`Event.kind`）暴露的是一类系统性问题——能力早就存在，
但语义挂在字符串前缀约定上，台账又记成「未落地」。这类问题靠人读文档发现不了，
但可以机械地扫出来：

1. **零读取字段**：dataclass / NamedTuple / TypedDict 声明了字段，包内却从没读过。
   要么是留给宿主的扩展点（合理，但该有注释说明），要么是空壳契约（该删或该接线）。
2. **命名约定分派**：``startswith(...)`` 收字面量、或把前缀常量元组拿去做判定的地方。
   这类代码里「改个名字就改了语义」，正是 R9 那类问题的源头。

**没做的那一项**：``Protocol`` 声明的方法是否有人实现——SDK 的协议本来就是留给宿主
实现的，扫出来几乎全是「正常」，只会制造噪声。要查这个得先区分「宿主实现」与「包内
实现」，那是另一个问题。

**置信度是这套结论的生命线**：静态分析分不清 ``x.type`` 里的 ``x`` 是哪个类，所以
字段名越通用（``name`` / ``value`` / ``id``），「零读取」越可能是误判。脚本因此给出
三档置信度，并且**只把高置信项当结论**，低置信项一律标注「需人工看」。宁可少报，
也不要拿一堆误报去催人删代码。

用法::

    python scripts/audit_fields.py                      # 打印概览
    python scripts/audit_fields.py --out ../docs/实施/审计-字段使用情况.md
"""

from __future__ import annotations

import argparse
import ast
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

#: 名字过于通用，`零读取` 结论不可信（它们极可能被别的对象读，只是静态分析分不清）
GENERIC_NAMES = frozenset(
    {
        "args",
        "body",
        "code",
        "content",
        "count",
        "data",
        "detail",
        "error",
        "headers",
        "id",
        "index",
        "items",
        "key",
        "kind",
        "level",
        "limit",
        "message",
        "metadata",
        "name",
        "offset",
        "options",
        "params",
        "payload",
        "reason",
        "result",
        "role",
        "size",
        "source",
        "state",
        "status",
        "target",
        "text",
        "timestamp",
        "title",
        "type",
        "value",
        "version",
    }
)

#: 这些装饰器说明「这是个数据类」，其 AnnAssign 就是要审的字段
DATA_CLASS_DECORATORS = frozenset({"dataclass", "define", "frozen"})
DATA_CLASS_BASES = frozenset({"NamedTuple", "TypedDict"})


@dataclass(frozen=True)
class FieldInfo:
    """一个被声明的字段。"""

    module: str
    cls: str
    name: str
    cls_kind: str
    lineno: int


@dataclass
class Usage:
    """一个字段名被读取的情况。

    分开记「包内」与「包外」是本脚本的核心口径：只在 tests / examples 里被读的字段
    属于**对外 API**（合理），包内包外都没人读才是真可疑。第一版没分这两档，把
    ``AgentResult.steps`` 这种「demo 在用」的字段全报成了空壳——误报会直接毁掉报告的可信度。
    """

    package_reads: int = 0
    external_reads: int = 0
    files: set[str] = field(default_factory=set)
    only_in_post_init: bool = True


@dataclass(frozen=True)
class ConventionSite:
    """一处「靠命名约定做分派」的代码。"""

    module: str
    lineno: int
    snippet: str


def _module_name(path: Path, root: Path) -> str:
    """把文件路径变成 ``a/b/c.py`` 形态的模块标识（不依赖包名，报告里够用）。"""
    return path.relative_to(root).as_posix()


def _class_kind(node: ast.ClassDef) -> str | None:
    """判断这个类是不是「数据类」，是的话返回类别。"""
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        name = getattr(target, "id", None) or getattr(target, "attr", None)
        if name in DATA_CLASS_DECORATORS:
            return "dataclass"
    for base in node.bases:
        name = getattr(base, "id", None) or getattr(base, "attr", None)
        if name in DATA_CLASS_BASES:
            return name.lower()
    return None


def collect_fields(paths: list[Path], root: Path) -> tuple[list[FieldInfo], dict[str, set[str]]]:
    """扫出所有数据类字段，以及「哪些类声明了这个字段名」。"""
    fields: list[FieldInfo] = []
    declared_by: dict[str, set[str]] = defaultdict(set)

    for path in paths:
        module = _module_name(path, root)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:  # pragma: no cover - 包里不该有语法错误
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            kind = _class_kind(node)
            if kind is None:
                continue
            for child in node.body:
                if isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name):
                    name = child.target.id
                    fields.append(
                        FieldInfo(
                            module=module,
                            cls=node.name,
                            name=name,
                            cls_kind=kind,
                            lineno=child.lineno,
                        )
                    )
                    declared_by[name].add(f"{module}:{node.name}")
    return fields, declared_by


def collect_reads(
    package_paths: list[Path],
    package_root: Path,
    external_paths: list[Path],
    external_root: Path,
) -> tuple[dict[str, Usage], list[ConventionSite]]:
    """统计每个字段名被读取的次数（包内 / 包外分开记），并找出命名约定分派点。"""
    usages: dict[str, Usage] = defaultdict(Usage)
    sites: list[ConventionSite] = []

    tagged = [(path, package_root, True) for path in package_paths]
    tagged += [(path, external_root, False) for path in external_paths]

    for path, root, inside_package in tagged:
        module = _module_name(path, root)
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source)
        except SyntaxError:  # pragma: no cover
            continue

        # 逐函数统计：用于判断「只在 __post_init__ 里被读」
        post_init_attrs: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name != "__post_init__":
                    continue
                for inner in ast.walk(node):
                    if isinstance(inner, ast.Attribute) and isinstance(inner.ctx, ast.Load):
                        post_init_attrs.add(inner.attr)

        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                usage = usages[node.attr]
                if inside_package:
                    usage.package_reads += 1
                else:
                    usage.external_reads += 1
                usage.files.add(module)
                if node.attr not in post_init_attrs:
                    usage.only_in_post_init = False

            # 命名约定分派：startswith(<常量元组/字符串字面量>)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in {"startswith", "endswith"} and node.args:
                    arg = node.args[0]
                    literal = isinstance(arg, (ast.Tuple, ast.List, ast.Constant))
                    if literal:
                        snippet = ast.get_source_segment(source, node) or node.func.attr
                        sites.append(
                            ConventionSite(
                                module=module,
                                lineno=node.lineno,
                                snippet=" ".join(snippet.split())[:100],
                            )
                        )

    return dict(usages), sites


def classify(field_info: FieldInfo, usage: Usage, declared_by: dict[str, set[str]]) -> str:
    """给一个零读取字段判置信度。

    - ``high``：字段名在全包只属于 1~2 个类，且不是通用名 → 基本可以当结论
    - ``mid``：属于 3~5 个类，或通用名但读取为 0 → 值得逐条看
    - ``low``：名字太通用（``value`` / ``error`` 之类）→ 静态分析分不清，只提示
    """
    owners = len(declared_by.get(field_info.name, ()))
    if field_info.name in GENERIC_NAMES:
        return "low"
    if owners <= 2:
        return "high"
    if owners <= 5:
        return "mid"
    return "low"


def build_report(package: Path, external_dirs: list[Path]) -> str:
    """扫包与消费方，拼出 markdown 报告。"""
    package_paths = sorted(package.rglob("*.py"))
    external_paths: list[Path] = []
    for directory in external_dirs:
        if directory.is_dir():
            external_paths.extend(sorted(directory.rglob("*.py")))

    fields, declared_by = collect_fields(package_paths, package)
    usages, sites = collect_reads(
        package_paths,
        package,
        external_paths,
        external_dirs[0].parent if external_dirs else package,
    )

    # 三档：两处都没人读 / 只对外暴露 / 包内有读（最后这档不报）
    dead: list[tuple[FieldInfo, str]] = []
    external_only: list[tuple[FieldInfo, int]] = []
    for info in fields:
        usage = usages.get(info.name) or Usage()
        if usage.package_reads == 0 and usage.external_reads == 0:
            dead.append((info, classify(info, usage, declared_by)))
        elif usage.package_reads == 0:
            external_only.append((info, usage.external_reads))

    order = {"high": 0, "mid": 1, "low": 2}
    dead.sort(key=lambda pair: (order[pair[1]], pair[0].module, pair[0].lineno))
    external_only.sort(key=lambda pair: (-pair[1], pair[0].module, pair[0].lineno))

    high = [pair for pair in dead if pair[1] == "high"]
    mid = [pair for pair in dead if pair[1] == "mid"]
    low = [pair for pair in dead if pair[1] == "low"]

    lines: list[str] = []
    write = lines.append
    write("# 字段级审计：声明了但没人读 / 语义藏在命名约定里")
    write("")
    write("> 生成物，勿手改。重新生成：")
    write("> ```bash")
    write("> cd sdk && .venv/bin/python scripts/audit_fields.py \\")
    write(">     --out ../docs/实施/审计-字段使用情况.md")
    write("> ```")
    write("")
    write("## 概览")
    write("")
    write("| 指标 | 数值 |")
    write("|---|---|")
    write(f"| 扫描文件（SDK 包） | {len(package_paths)} |")
    write(f"| 扫描文件（消费方：tests / examples / scripts） | {len(external_paths)} |")
    write(f"| 数据类字段声明 | {len(fields)} |")
    write(f"| 不重复字段名 | {len(declared_by)} |")
    write(f"| **包内包外都没人读**（高置信） | **{len(high)}** |")
    write(f"| 包内包外都没人读（需人工） | {len(mid)} |")
    write(f"| 包内包外都没人读（名字过于通用） | {len(low)} |")
    write(f"| 只被消费方读（对外 API） | {len(external_only)} |")
    write(f"| name 约定分派点 | {len(sites)} |")
    write("")
    write("**口径**：分「包内」与「包外」两处读取来源。只在 `tests` / `examples` 里被读的字段")
    write("属于**对外 API**（合理，单独列），包内包外都没人读才可能是空壳。第一版没分这两档，")
    write("把 `AgentResult.steps` 这种「demo 在用」的字段全报成了空壳。")
    write("误报比漏报更糟：一份要人逐条复核的报告，等于没人会看。")
    write("")

    write("## 一、包内包外都没人读（高置信）")
    write("")
    if high:
        write("字段名在 SDK 内只属于 1~2 个类、不是通用名，且**任何地方都没读过**。")
        write("三种处理：删掉 / 补接线 / 注明「留给宿主的扩展点」。")
        write("")
        write("| 字段 | 所属类 | 位置 |")
        write("|---|---|---|")
        for info, _ in high:
            where = f"`{info.module}:{info.lineno}`"
            write(f"| `{info.name}` | `{info.cls}`（{info.cls_kind}） | {where} |")
    else:
        write("（无）")
    write("")

    write("## 二、包内包外都没人读（需人工确认 / 名字过于通用）")
    write("")
    needs_eye = mid + low
    if needs_eye:
        write("`mid`：字段名属于 3~5 个类；`low`：名字本身就是 `value` / `error` 这类通用词。")
        write("静态分析分不清 `x.value` 里的 `x` 是哪个对象，**不要**据此删代码。")
        write("")
        write("| 字段 | 所属类 | 位置 | 档位 |")
        write("|---|---|---|---|")
        for info, tier in needs_eye:
            write(f"| `{info.name}` | `{info.cls}` | `{info.module}:{info.lineno}` | {tier} |")
    else:
        write("（无）")
    write("")

    write("## 三、只被消费方读（对外 API，供核对）")
    write("")
    if external_only:
        write("包内没人读、但 `tests` / `examples` 在用。这**通常是正常的对外 API**，")
        write("列出来是为了回答「这个字段到底算不算有人用」——按次数排序，尾部几个值得看一眼。")
        write("")
        write("| 字段 | 所属类 | 位置 | 消费方读取次数 |")
        write("|---|---|---|---|")
        for info, reads in external_only:
            write(f"| `{info.name}` | `{info.cls}` | `{info.module}:{info.lineno}` | {reads} |")
    else:
        write("（无）")
    write("")

    write("## 四、命名约定分派点（`startswith` / `endswith` 收字面量）")
    write("")
    if sites:
        write("这类代码把**语义挂在字符串前缀**上：改个名字就改了行为，而改的人不会知道。")
        write("`Event.kind`（R9）就是从这类代码里长出来的——先在 `default_policy_of` 里按前缀")
        write("判定投递语义，后来才补上显式字段。每一处都该能回答「为什么不显式声明」。")
        write("")
        write("| 位置 | 代码 |")
        write("|---|---|")
        for site in sites:
            snippet = site.snippet.replace("|", "\\|")
            write(f"| `{site.module}:{site.lineno}` | `{snippet}` |")
    else:
        write("（无）")
    write("")
    write("---")
    write("")
    write("## 怎么用这份报告")
    write("")
    write("1. **第一节逐条处理**：删、接线、或补一句「为什么留给宿主」的注释；")
    write("2. **第二节不删代码**，只在改到相关模块时顺手确认；")
    write("3. **第四节不必全改**，但被点到的地方要想清楚为什么不显式化；")
    write("4. 这份报告是**清单不是判决**：低置信项拿去做删除会误伤。")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="字段级审计：零读取字段 + 命名约定分派点")
    parser.add_argument("--out", help="把 markdown 报告写到这个路径（默认打印到 stdout）")
    parser.add_argument(
        "--usage-paths",
        default="tests,examples,scripts",
        help="消费方目录（逗号分隔，相对当前工作目录），用来区分「对外 API」与「真空壳」",
    )
    parser.add_argument(
        "--package",
        default="apexpilot-framework/src/apexpilot",
        help="要扫的包目录（相对当前工作目录）",
    )
    args = parser.parse_args(argv)

    package = Path(args.package).resolve()
    if not package.is_dir():
        sys.stderr.write(f"找不到包目录：{package}\n")
        return 2

    external_dirs = [Path(item).resolve() for item in args.usage_paths.split(",") if item]
    report = build_report(package, external_dirs)

    if args.out:
        out = Path(args.out).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(report, encoding="utf-8")
        sys.stdout.write(f"报告已写入 {out}\n")
    else:
        sys.stdout.write(report)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
