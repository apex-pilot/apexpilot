<!-- 本文件由 sdk/workbench/scripts/gen-docs.mjs 从 sdk/workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# cli

共 2 项：可用 2。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [命令行 apex](#cliapex) | 可用 | 一条命令完成版本查看、环境自检、最小项目生成与插件脚手架生成。 |
| [插件契约检查](#clicontract) | 可用 | 对着一个插件目录跑完十余项契约检查：manifest 是否合法、ABI 是否兼容、register 能否装配、工具命名与描述是否合规。 |

---

<a id="cliapex"></a>

### 命令行 apex

- 标识：`cli.apex`
- 状态：**可用**

**是什么。** 一条命令完成版本查看、环境自检、最小项目生成与插件脚手架生成。

**解决什么。** 装完包之后第一件事是确认「装对了没有」。靠人记一堆 import 路径去自查，迟早漏；doctor 把这些判断变成一条命令和一个退出码，CI 能直接用。

**不做什么。** 不做交互式向导（无参数即打印用法，不在终端里卡住等输入），不替你做 pip install，不做部署。

#### SDK 用法

```python
# 四个命令都是纯函数，返回退出码 —— 也能在脚本里直接调用
from apexpilot.cli import main

raise SystemExit(main(["doctor", "--json"]))
```

#### HTTP 用法

```bash
# CLI 没有 HTTP 接口。四个命令：
apex version                 # 版本与宿主 ABI
apex doctor                  # 10 项环境自检，有失败项则退出码 1
apex doctor --json           # 同一份结果，给 CI 解析
apex init .                  # 生成可立即运行的最小项目
apex plugin new user_profile            # 生成插件脚手架（含自带契约测试）
apex plugin new user_profile --no-tests # 只要骨架
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `command` | `enum(version\|doctor\|init\|plugin)` | 是 | 子命令；不带子命令时打印用法并退出 0 |
| `--json` | `boolean` | 否 | 仅 doctor 与 contract 支持，输出机器可读结果 |
| `--no-tests` | `boolean` | 否 | 仅 plugin new 支持，不生成 tests/ 目录 |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `exit_code` | `integer` | 否 | 0 成功；doctor 检出失败项为 1；非法插件名为 2 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `EXIT_2` | 插件名不合法（须为小写字母开头的标识符） | apex plugin new Bad-Name |
| `EXIT_1` | doctor 检出失败项 | 往 kernel 任一模块顶层加一行 import requests，再跑 apex doctor |

相关：`kernel.app-factory`

<a id="clicontract"></a>

### 插件契约检查

- 标识：`cli.contract`
- 状态：**可用**

**是什么。** 对着一个插件目录跑完十余项契约检查：manifest 是否合法、ABI 是否兼容、register 能否装配、工具命名与描述是否合规。

**解决什么。** 插件作者交给我们之前，应该能自己确认"这个插件装得进去吗"。等到集成阶段才发现 id 撞名或 ABI 不兼容，返工成本高一个数量级。

**不做什么。** 不做功能正确性测试（那是业务自己的测试），不代跑安装（要求先装好就成先有鸡才有蛋），不改插件代码。

#### SDK 用法

```python
# 也能当库调用，返回值即退出码
from apexpilot.contract import run

raise SystemExit(run("./user_profile", print))
```

#### HTTP 用法

```bash
# 无 HTTP 接口，命令入口：
apex contract ./user_profile
apex contract --json ./user_profile   # 给 CI 解析
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `target` | `string` | 是 | 插件包目录（需含 __init__.py），不要求已安装 |
| `--json` | `boolean` | 否 | 输出机器可读结果 |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `checks` | `array<Check>` | 否 | 每项含 name / status（ok\|warn\|fail）/ detail |
| `exit_code` | `integer` | 否 | 0 全部通过；有 fail 项即 1 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `E_NOT_A_PACKAGE` | 目录里没有 __init__.py，不是 Python 包 | apex contract ./README.md 所在目录 |
| `E_IMPORT_FAILED` | 插件 import 时抛异常（含工具 id 形态非法这类装饰期错误） | 把工具 id 写成 "demo_plugin:echo"，@tool 会在 import 期就拒绝 |

相关：`cli.apex`、`kernel.app-factory`
