"""模块清单与依赖闭包：让“可选模块能否独立启停”成为可计算的事实。

职责边界：

- 只操作 manifest 数据，**不 import 任何具体模块**、不装配路由、不管模块内部结构；
- 注册表是普通对象，状态全在实例上（模块图由持有者创建并注入），没有模块级 registry。

三点行为约定（都有测试固定）：

1. **缺依赖显式报错**，而不是静默跳过——静默跳过会让“模块没生效”看起来像“功能不存在”；
2. **只校验被启用模块**的依赖：关掉某个可选模块时，它的依赖不必装配；
3. **拓扑序**：依赖先于被依赖者出现在 :meth:`ModuleRegistry.resolve` 的结果里，
   保证 startup 顺序正确（shutdown 取反序即可）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Mapping

from .abi import parse_abi
from .errors import (
    CircularDependencyError,
    DuplicateModuleError,
    MissingDependencyError,
    UnknownModuleError,
)

__all__ = ("ModuleManifest", "NodeDecl", "RouterSpec", "ModuleRegistry")

#: 依赖环在错误信息里的连接符，形如 ``a → b → c → a``。
_CYCLE_ARROW = " → "


def _require_text(value: object, field_name: str) -> str:
    """非空字符串校验；返回去空白后的值。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} 必须是非空字符串，当前为 {value!r}")
    return value.strip()


@dataclass(frozen=True)
class NodeDecl:
    """模块声明它实现哪些节点类型、每个类型支持哪些 config 版本。

    ``versions`` 必须是**显式列举**，不能用区间表达「1 到 2」：节点版本号会稀疏
    （作者可能直接跳到 3），区间会谎报支持不存在的版本。列表通常 ≤ 3 项，
    「无重复」「升版本必须同时加进列表」都能写成断言。裁决见
    ``docs/实施/裁决-Q09.md`` §4。
    """

    type: str
    versions: tuple[int, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.type, str) or not self.type.strip():
            raise ValueError(f"节点 type 必须是非空字符串，当前为 {self.type!r}")
        object.__setattr__(self, "versions", tuple(self.versions))
        if not self.versions:
            raise ValueError(f"节点 {self.type!r} 的 versions 不能为空——不支持任何版本等于不声明")
        for version in self.versions:
            if not isinstance(version, int) or isinstance(version, bool) or version < 1:
                raise ValueError(f"节点 {self.type!r} 的版本必须是正整数，当前为 {version!r}")
        duplicated = sorted({v for v in self.versions if self.versions.count(v) > 1})
        if duplicated:
            raise ValueError(f"节点 {self.type!r} 的 versions 有重复：{duplicated}")


@dataclass(frozen=True)
class McpExposure:
    """本模块对 MCP 客户端暴露哪些工具（Q-11 白名单，R4）。

    ``tools`` 存**工具短名**（不含 ``module:`` 前缀），在 server 装配时才拼成完整
    id。存完整 id 的话，manifest 就得知道自己的模块前缀，而那本来是 registry 的
    职责——同一个模块换个前缀就全错。

    **默认不暴露**（``ModuleManifest.mcp = None``）而不是默认暴露：可回收性不
    对称。漏列一个工具只需加一行；漏排一个敏感工具则是不可回收的数据事故——
    客户端可能已经调过了。
    """

    tools: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.tools, tuple):
            object.__setattr__(self, "tools", tuple(self.tools))
        seen: set[str] = set()
        for name in self.tools:
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"McpExposure.tools 里的工具名必须是非空字符串：{name!r}")
            if name in seen:
                raise ValueError(f"McpExposure.tools 重复声明工具 {name!r}")
            if name != name.strip():
                raise ValueError(f"McpExposure.tools 里的工具名不能带首尾空白：{name!r}")
            seen.add(name)


@dataclass(frozen=True)
class ModuleManifest:
    """一个模块的自描述：唯一标识、版本、ABI、依赖、对外能力、默认启用开关。

    它是“一功能一 manifest”原则的唯一事实源；``requires`` / ``provides`` 存 id 字符串，
    不存模块对象——存对象会让“启用清单”变成“已 import 清单”，失去关闭可选模块的能力。

    ``abi`` 与 ``version`` 是两条独立的轴：前者是模块与宿主之间的接口契约，只由宿主
    接口变更推动；后者是模块自身实现版本。兼容判定只看 ``abi``（见 ``kernel/abi.py``）。
    """

    id: str
    version: str
    abi: str
    requires: tuple[str, ...] = ()
    provides: tuple[str, ...] = ()
    overrides: tuple[str, ...] = ()
    nodes: tuple[NodeDecl, ...] = ()
    enabled_by_default: bool = False
    description: str = ""
    #: MCP 暴露面（Q-11）。``None`` 表示不向 MCP 客户端暴露任何工具。
    mcp: McpExposure | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", _require_text(self.id, "id"))
        object.__setattr__(self, "version", _require_text(self.version, "version"))
        object.__setattr__(self, "abi", _require_text(self.abi, "abi"))
        # 形态在构造期就校验到底：装配到一半才发现 abi 写错，代价是整个启动失败
        parse_abi(self.abi)
        object.__setattr__(self, "requires", tuple(self.requires))
        object.__setattr__(self, "provides", tuple(self.provides))
        object.__setattr__(self, "overrides", tuple(self.overrides))
        object.__setattr__(self, "nodes", tuple(self.nodes))
        declared: dict[str, NodeDecl] = {}
        for decl in self.nodes:
            if not isinstance(decl, NodeDecl):
                raise TypeError(
                    f"模块 {self.id!r} 的 nodes 只能包含 NodeDecl，当前出现 {type(decl).__name__}"
                )
            if decl.type in declared:
                raise ValueError(f"模块 {self.id!r} 重复声明节点类型 {decl.type!r}")
            declared[decl.type] = decl
        if self.id in self.requires:
            raise ValueError(f"模块 {self.id!r} 的 requires 不能包含自身（自依赖无法编排启停顺序）")
        for target in self.overrides:
            _require_text(target, "overrides 里的工具 id")
        if self.mcp is not None and not isinstance(self.mcp, McpExposure):
            raise TypeError(
                f"模块 {self.id!r} 的 mcp 必须是 McpExposure 或 None，"
                f"当前为 {type(self.mcp).__name__}"
            )


@dataclass(frozen=True)
class RouterSpec:
    """路由装配指令：只描述“去哪取路由、挂什么前缀”，不持有路由对象。

    ``module_path`` 刻意用字符串（延迟 import），这样登记 manifest 时不会把业务模块
    拉进 import 链——否则“关闭模块”就只是把路由藏起来，代码照样被加载。
    """

    module_path: str
    prefix: str
    requires: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "module_path", _require_text(self.module_path, "module_path"))
        object.__setattr__(self, "prefix", _require_text(self.prefix, "prefix"))


@dataclass(frozen=True)
class _Walk:
    """一次依赖遍历的结果：拓扑序 + 缺失依赖明细。内部值对象，不外露。"""

    order: tuple[str, ...] = ()
    missing: tuple[tuple[str, tuple[str, ...]], ...] = field(default=())


class ModuleRegistry:
    """模块登记与依赖解析。

    每个实例一份注册表；同一进程里多个 app 各自持有自己的注册表，互不可见。
    """

    __slots__ = ("_modules",)

    def __init__(self) -> None:
        self._modules: dict[str, ModuleManifest] = {}

    # ---------------------------------------------------------------- 登记与查询
    def register(self, manifest: ModuleManifest) -> None:
        """登记一个模块。

        :raises DuplicateModuleError: 同 id 已登记（取“拒绝”而非静默覆写：
            覆写会让“最终生效的是哪份 manifest”不可推断）
        """
        if not isinstance(manifest, ModuleManifest):
            raise TypeError(f"manifest 必须是 ModuleManifest，当前为 {type(manifest).__name__}")
        if manifest.id in self._modules:
            raise DuplicateModuleError(f"模块 {manifest.id!r} 已登记，不允许重复注册")
        self._modules[manifest.id] = manifest

    def get(self, module_id: str) -> ModuleManifest:
        """按 id 取 manifest。

        :raises UnknownModuleError: 该 id 未登记
        """
        key = _require_text(module_id, "module_id")
        manifest = self._modules.get(key)
        if manifest is None:
            raise UnknownModuleError(f"模块 {key!r} 未登记（已登记：{sorted(self._modules)}）")
        return manifest

    def all_manifests(self) -> tuple[ModuleManifest, ...]:
        """全部 manifest，按登记顺序（便于稳定输出诊断信息）。"""
        return tuple(self._modules.values())

    def snapshot(self) -> dict[str, ModuleManifest]:
        """当前登记表的快照，供插件装配失败时整批回滚。

        与 ``ToolRegistry.snapshot()`` 配套：回滚必须两边一起退，否则会出现
        “工具还在、manifest 没了”（或反过来）的半成品状态。
        """
        return dict(self._modules)

    def restore(self, snapshot: Mapping[str, ModuleManifest]) -> None:
        """把登记表整体还原到某个快照。"""
        if not isinstance(snapshot, dict):
            raise ValueError("快照格式不对：只能传 ModuleRegistry.snapshot() 的返回值")
        for value in snapshot.values():
            if not isinstance(value, ModuleManifest):
                raise ValueError("快照格式不对：值必须是 ModuleManifest")
        self._modules = dict(snapshot)

    # ------------------------------------------------------------------ 依赖解析
    def resolve(self, enabled: Iterable[str]) -> tuple[ModuleManifest, ...]:
        """把启用清单展开成闭包并返回**拓扑序**（依赖在前）。

        :raises UnknownModuleError: 启用清单里有未登记的 id
        :raises MissingDependencyError: 闭包内有依赖未登记（信息给出缺哪个、被谁需要）
        :raises CircularDependencyError: 依赖成环（信息给出完整环路径）
        """
        roots = self._unique(enabled)
        unknown = tuple(module_id for module_id in roots if module_id not in self._modules)
        if unknown:
            raise UnknownModuleError(f"启用清单里的模块未登记：{', '.join(unknown)}")

        walk = self._walk(roots)
        if walk.missing:
            raise MissingDependencyError(self._format_missing(walk.missing))
        return tuple(self._modules[module_id] for module_id in walk.order)

    def missing_dependencies(self, enabled: Iterable[str]) -> dict[str, tuple[str, ...]]:
        """列出被启用闭包里“依赖未登记”的模块，键为模块 id，值为缺失的依赖 id 元组。

        用于启动前给出完整问题清单（``resolve`` 只报第一个致命错误）。
        启用清单里未登记的 id 本身不在这里报——那是 ``resolve`` 的 ``UnknownModuleError``。
        """
        roots = tuple(m for m in self._unique(enabled) if m in self._modules)
        walk = self._walk(roots)
        return {module_id: deps for module_id, deps in walk.missing}

    # -------------------------------------------------------------------- 内部
    @staticmethod
    def _unique(enabled: Iterable[str]) -> tuple[str, ...]:
        """去掉重复 id 并保持给定顺序（重复启用不等于启用两次）。"""
        seen: dict[str, None] = {}
        for item in enabled:
            seen[_require_text(item, "module_id")] = None
        return tuple(seen)

    def _walk(self, roots: tuple[str, ...]) -> _Walk:
        """深度优先遍历依赖闭包：产出拓扑序与缺失依赖，遇环立即抛错。

        模块图规模是“几十个节点”量级，用递归足够；环检测靠三色标记 + 路径栈，
        命中环时按栈中位置截出完整环路径，而不是只报“存在循环依赖”。
        """
        order: list[str] = []
        state: dict[str, int] = {}
        path: list[str] = []
        missing: dict[str, list[str]] = {}

        visiting, done = 1, 2

        def visit(module_id: str) -> None:
            current = state.get(module_id, 0)
            if current == done:
                return
            if current == visiting:
                start = path.index(module_id)
                cycle = _CYCLE_ARROW.join(path[start:] + [module_id])
                raise CircularDependencyError(f"模块依赖成环：{cycle}")

            manifest = self._modules[module_id]
            state[module_id] = visiting
            path.append(module_id)
            for dep in manifest.requires:
                if dep not in self._modules:
                    missing.setdefault(module_id, []).append(dep)
                    continue
                visit(dep)
            path.pop()
            state[module_id] = done
            order.append(module_id)

        for root in roots:
            visit(root)

        return _Walk(
            order=tuple(order),
            missing=tuple(
                (module_id, tuple(sorted(set(deps)))) for module_id, deps in sorted(missing.items())
            ),
        )

    @staticmethod
    def _format_missing(missing: tuple[tuple[str, tuple[str, ...]], ...]) -> str:
        """拼“缺哪个模块、被谁需要”，一条一句，便于直接对着日志改 manifest。"""
        parts = [f"{module_id} 需要 {', '.join(deps)}" for module_id, deps in missing]
        return "缺少依赖模块：" + "；".join(parts)
