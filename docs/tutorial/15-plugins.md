# 15 插件

## 本章目标

让新能力可以**不发版**就装上，并且装坏了能干净地退回去。

**本章结束你有**：一个插件包的标准形态、一个能告诉你「卡在哪一步、怎么修」的加载器，
以及为什么它不做热卸载。

---

## 15.1 插件契约只有三件东西

插件包（一个普通的 Python 包）必须暴露三个成员：

```python
# my_plugin/__init__.py
from typing import Any

from apexpilot.agentkit import register_tools, tool
from apexpilot.kernel import SUPPORTED_ABI, ModuleManifest

MANIFEST = ModuleManifest(
    id="my_plugin",
    version="0.1.0",
    abi=f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}",   # 别硬写版本号，跟着宿主走
    description="查 Kafka 的工具集",
)


@tool(id="module:my_plugin.query", description="查 Kafka 消息")
def query_kafka(topic: str) -> dict[str, Any]:
    """按 topic 查一批消息。

    Args:
        topic: 主题名
    """
    return {"topic": topic, "messages": []}


TOOLS = (query_kafka,)


def register(app: Any) -> None:
    """标准装配：登记 manifest + 注册工具。"""
    app.ctx.modules.register(MANIFEST)
    register_tools(app.ctx.tool_registry, TOOLS)
```

| 成员 | 作用 |
|---|---|
| `MANIFEST` | 自描述：id、版本、ABI、依赖、对外能力 |
| `TOOLS` | 工具元组，加载器要做预检 |
| `register(app)` | 真正的装配动作，由插件作者写 |

两处容易写错：

**`abi` 不要硬写成 `"1.x"`**，用 `f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}"`。硬写的
版本号在宿主升级 ABI 后会突然不兼容，而插件其实一行没改。

**工具 id 必须带自己的命名空间**：`module:<manifest.id>.<name>`。加载器在 `namespace`
阶段检查的就是这一条——工具 id 占用了别人的前缀（比如 `core.*`）会被拒，否则一个插件
就能冒充宿主内置工具。

**声明的 id 和报告里的 id 不是同一个字符串。** 你写 `module:my_plugin.query`，
工具注册表里存的就是它（`app.ctx.tool_registry.find("module:my_plugin.query")` 能查到）；
但 `PluginReport.tools` 里看到的是**规范化形式** `module_my_plugin__query`（冒号与点换成
下划线，分隔用双下划线）：

```
good           ok=True  tools=('module_fixture_good__echo',)
                                    ↑ 插件里写的是 module:fixture_good.echo
```

做日志匹配、断言、运维核对时别把这两套混用——它们是同一件东西的两种写法。

`apex plugin new <name>` 生成这个骨架，`apex contract` 验收契约。

**为什么 `register` 要单独存在，而不是加载器直接读 `TOOLS` 装上**：因为真实插件不止注册
工具，还要注册节点、模块、配置项。把装配动作交给插件作者写，加载器就只负责「按顺序检查 +
出错回滚」这一件事。

## 15.2 加载：不抛异常，结论都在返回值里

```python
from apexpilot.kernel.plugin import PluginLoader

loader = PluginLoader(app)
report = loader.load("my_plugin")
if not report.ok:
    log.error("插件 %s 在 %s 阶段失败：%s（建议：%s）",
              report.package, report.stage, report.reason, report.remedy)
```

`load()` **不抛插件异常**——成功与失败共用同一个 `PluginReport` 形状：

```python
PluginReport(
    ok: bool,
    package: str,
    module_id: str = "",
    tools: tuple[str, ...] = (),
    duration_ms: float,
    stage: PluginStage | None = None,
    reason: str = "",
    remedy: str = "",      # ← 怎么修
)
```

`remedy` 是关键字段。没有它，运维只知道「插件加载失败」，不知道该改 ABI 还是改代码。

## 15.3 九个阶段：卡在哪一步

```python
PluginStage: import / contract / manifest / abi / duplicate
             namespace / dependency / register / verify
```

| 阶段 | 检查什么 | 典型 remedy |
|---|---|---|
| `import` | 包能不能导入 | 确认包已安装、包名拼写；缺依赖由宿主决定装不装 |
| `contract` | 三个成员齐不齐 | 用 `apex plugin new` 生成骨架 |
| `manifest` | 是不是**真** `ModuleManifest` | 从 `apexpilot.kernel` 导入，别自己拼同名对象 |
| `abi` | 与宿主 ABI 兼容 | 报错文本含四要素：插件要求 / 宿主 / 原因 / 修复 |
| `duplicate` | module id 是否已登记 | **同名拒绝，不覆写** |
| `namespace` | 工具 id 是否占用了别人的命名空间 | 换前缀 |
| `dependency` | `requires` 是否都满足 | 先装依赖模块 |
| `register` | 插件自己的装配代码是否跑通 | 看插件日志；已回滚，宿主状态未污染 |
| `verify` | 装完自检 | 检查插件声明的能力是否真的注册上了 |

`manifest` 阶段特意用 `isinstance` 而不是鸭子类型：

```python
if not isinstance(manifest, ModuleManifest):
    return fail(PluginStage.MANIFEST, f"MANIFEST 必须是 ModuleManifest，当前 {type(manifest).__name__}",
                "从 apexpilot.kernel 导入 ModuleManifest，不要自己拼一个同名对象")
```

自己拼一个「长得像」的对象，字段类型可能不对，而错误会在**很久以后**的某次装配里以
完全不相干的形式炸出来。

`duplicate` 阶段**同名拒绝不覆写**：允许覆写的话，「现在跑的是哪个版本」取决于加载顺序。

### 实测：六种写错的插件，各卡在哪一步

框架自带一组故障样例（`tests/plugin_fixtures/`，每个模块名就是它错在哪）。实测输出：

```
good           ok=True  stage=-          tools=('module:fixture_good.echo',)

boom           ok=False stage=register   reason: register() 抛错：RuntimeError: 装配到一半崩了
                                        remedy: 已回滚到装配前状态，宿主未被污染；修好插件再试
               → boom 之后工具残留: []          ← 关键：一个都没留下

no_manifest    ok=False stage=verify     reason: MANIFEST 没有登记
                                        remedy: register() 必须同时登记 MANIFEST 与 TOOLS 里的全部工具

fake_manifest  ok=False stage=manifest   reason: MANIFEST 必须是 ModuleManifest，当前 dict

wrong_ns       ok=False stage=namespace  reason: 工具 'module:someone_else.search' 不属于本模块
                                        remedy: 把 @tool(id=...) 改成 module:fixture_wrong_ns.<名称>

good（第二次） ok=False stage=duplicate  reason: 模块 'fixture_good' 已登记（同名取拒绝，不覆写）
```

两个细节值得单独看：

**`boom` 的残留是空列表。** 它先登记了 manifest、注册了工具，然后才抛异常——如果没有
回滚，那个工具会留在注册表里，和 manifest 对不上。现在一个都没留下。

**`no_manifest` 卡在 `verify` 而不是 `contract`。** 因为它**有** `MANIFEST` 属性，
只是 `register()` 里忘了登记。`contract` 管的是「三个成员在不在」，`verify` 管的是
「`register` 跑完之后，你声明的东西是不是真的在宿主里」——**声明了却没装上**属于后者。

## 15.4 零残留：预检 + 快照回滚

`register(app)` 是**插件作者写的代码**，它会直接改宿主状态（往注册表里加东西）。如果它
跑到一半抛异常会怎样？

- 加了一半的注册表留在那里，宿主**不报错**；
- 表现是「某个工具时不时能用、时不时不能用」，或者「两个同名工具互相覆盖」；
- 这种半成品**比启动失败更难排查**，因为它不报错，只是行为诡异。

所以加载器在调 `register` 之前先拍快照，异常时回滚到快照：

```python
tools_before = app.ctx.tools.snapshot()
modules_before = app.ctx.modules.snapshot()
try:
    register(app)
except Exception as exc:
    self._rollback(tools_before, modules_before)     # 回到加载前的状态
    return fail(PluginStage.REGISTER, f"{type(exc).__name__}: {exc}")
```

这是「一次加载 = 一个事务」的实现方式：要么全装上，要么一点没装。

## 15.5 三个刻意的「不做」

| 不做 | 为什么 |
|---|---|
| **不自动扫描目录** | 装配期代码持有 `AppContext` 全权。自动扫描意味着「往某个目录丢个文件就能执行任意代码」。发现来源必须显式声明 |
| **不做热卸载** | 卸干净需要一张「谁在用」的登记表（工具被哪个 agent 引用、生成的事件流还有谁订着）。没有这张表就贸然卸载，留下的是悬空引用——比不卸载更危险 |
| **装配期不给沙箱** | 沙箱管的是**工具执行期**（ADR-003 的 Docker 短命容器指执行时）。`register` 是装配期，它必然要动宿主状态，隔离它等于不装 |

第二条最值得注意：**能力上做不到的事，就不要假装做了**。给一个「卸载」按钮但底层是
「从列表里删掉」，会让使用者以为已经干净了。

## 15.6 装哪里：三种入口

```python
loader.load("my_plugin")                    # 显式包名
loader.load_all(["a_plugin", "b_plugin"])   # 批量
loader.load_entry_points()                  # group = "apexpilot.plugins"
```

第三种走 `importlib.metadata.entry_points`：插件在自己的 `pyproject.toml` 里声明

```toml
[project.entry-points."apexpilot.plugins"]
my_plugin = "my_plugin"
```

装完 `pip install`，宿主启动时 `load_entry_points()` 就能发现它。**发现来源仍然是显式的**
——是你在 `pyproject.toml` 里声明的，不是扫描出来的。

`loader.loaded()` / `loaded_ids()` 查已装了什么。

## 15.7 插件能提供什么

不只是工具。`ModuleManifest` 的字段划定了边界：

```python
ModuleManifest(
    id="my_plugin",
    version="0.1.0",
    abi="1.x",
    requires=("core",),                 # 依赖别的模块 id
    provides=("tools:kafka",),          # 对外提供的能力
    overrides=(),                        # 显式覆盖哪个实现
    nodes=(NodeDecl(...),),              # 图节点类型
    enabled_by_default=False,
    mcp=McpExposure(tools=("query_kafka",)),   # ← MCP 暴露面
)
```

两个设计点：

**`requires` / `provides` 存 id 字符串，不存模块对象。** 存对象会让「启用清单」变成
「已 import 清单」——你想关掉一个可选模块，但它已经被 import 了，就关不掉。

**`abi` 与 `version` 是两条独立的轴。** `abi` 是模块与宿主之间的接口契约（只由宿主接口
变更推动），`version` 是模块自己的实现版本。兼容判定**只看 `abi`**。

**`mcp` 字段控制 MCP 暴露面**：`None` 表示**不向任何 MCP 客户端暴露**。这是第 13 章那条
「别把内部工具挂上去」的机制保障——默认 `None`，要暴露必须显式列出来。

## 15.8 现在你的项目能做什么

- 新工具/新节点可以做成插件，不发版、不重启就能装；
- 加载失败能定位到九个阶段之一，并给出修复建议；
- 加载是一个事务：要么全装上，要么一点没装；
- 不假装有热卸载，不自动扫描目录；
- MCP 暴露面默认关闭，要开必须显式声明。

> 🧪 **可以点着看**：`cd workbench && npm run dev` → 「使用方案」→ **⑨ 插件：装配、加载、拒绝**

## 下一章

现在系统能跑、能扩、能装插件了。但**改了 prompt 之后，你怎么知道行为没退化**？
每次都真打模型、每次都人工对比输出——这条路走不通。下一章：把模型调用录下来，让测试
不依赖供应商。
👉 [16 MCP 客户端与回放测试](16-mcp-replay.md)
