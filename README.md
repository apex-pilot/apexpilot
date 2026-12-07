# sdk/ 目录说明

本目录放 **Python SDK**，与 `packages/`（Node MCP 包）分开，各自单一职责。

```
sdk/
├── apexpilot-framework/     # ① 发布包本体 —— 只有这里的东西会被打出去
│   ├── pyproject.toml       #    核心 dependencies = []（零第三方依赖）
│   ├── README.md
│   └── src/apexpilot/
│       ├── kernel/          #    内核，必装，零第三方依赖
│       ├── agentkit/        #    自研 Agent 运行时
│       ├── gateway/         #    接入层
│       ├── adapters/        #    可替换实现
│       └── modules/         #    能力模块
├── docs/                    # ④ SDK 文档：quickstart + tutorial 01-17 + 生成物
│   ├── README.md            #    能力总览（生成）
│   ├── 能力清单.md          #    能力矩阵（生成，coverage.mjs）
│   ├── api/                 #    每模块一页（生成，gen-docs.mjs）
│   ├── tutorial/            #    17 章系统主线（手写）
│   └── quickstart.md        #    上手路径（手写）
├── tests/                   # ② 全部测试（22 文件 / 5232 行）
├── scripts/                 # ② 门禁：ci.sh + smoke_install.py
├── archive/                 # ③ 可移除区，整体删除无影响
├── pyproject.toml           # ② 工具配置锚点（ruff / pytest），不是包
├── uv.lock
└── README.md
```

## 目录职责与删除后果

删东西之前先看这张表。**`tests/` 和 `scripts/` 不是历史遗留，是门禁的执行体。**

| 目录 | 作用 | 删了会怎样 |
|---|---|---|
| `apexpilot-framework/` | 唯一的发布物：`uv build` 的输入，pip 安装的对象 | 整个项目没了。`src/` 里是全部产品代码 |
| `tests/` | `ci.sh` 第 2 步。22 个文件 5232 行回归保护，覆盖 kernel 的隔离/ABI/事件语义、agentkit 的 checkpoint fencing、engine 的并发与审批三道校验 | `ci.sh` 第 2 步直接失败退出（pytest 空收集返回码 5）。**更危险的是**：如果有人为了"先通过"把 `testpaths` 改空，那 wheel 构建和第 4 步冒烟**仍然会全绿** —— 门禁看起来过了，实际所有行为验证都消失了。这种"静默变弱"比直接报错难发现得多 |
| `scripts/` | `ci.sh` 是四步门禁的唯一入口；`smoke_install.py` 是 G-SDK-3 的唯一执行体（洁净环境装 wheel → 建应用 → 一次对话 → 一次工具调用） | 门禁入口消失。wheel 还能构建出来，但**"装出来的包到底能不能用"没有任何人验证** —— 打包漏子包、漏 `py.typed`、依赖漏声明这类问题会一路带到用户手里 |
| `docs/` | SDK 使用者的全部文档。`api/`、`README.md`、`能力清单.md` 由 `workbench/scripts/` 从 manifest 生成，改 manifest 后重跑 `npm run docs:gen`；`quickstart.md` 与 `tutorial/` 手写，由 `tests/test_docs_snippets.py` 守门 | 生成物仍在别处有一份残留副本，会被 `docs.contract.test.ts` 判为漂移；文档入口从根 README 直接断链 |
| `archive/` | 一次性验证、选型对比、旧实现留档。当前只有 `spike-t15/` | **无影响**。不进门禁、不进 wheel、无人 import，删完仍是完整可交付状态 |
| `pyproject.toml` | ruff / pytest 配置锚点（没有 `[project]` 段，不是包） | 工具会从文件所在目录一路向上找配置，落到仓库根 —— 根的 `addopts` 带 `--cov=server.* --cov-fail-under=70`，会误伤；ruff 也会用错规则集 |

判断某份内容该放哪，只问一句：**删掉它，门禁还能不能挡住回归？**
能挡 → 归 `archive/`；挡不住 → 它属于 `tests/` 或 `scripts/`。

## 怎么跑

```bash
cd sdk
uv venv --python 3.11 .venv
uv pip install -e './apexpilot-framework[dev,test]'

./scripts/ci.sh                    # 四步全跑：ruff → pytest → wheel → 洁净安装+冒烟
SKIP_INSTALL=1 ./scripts/ci.sh     # 只跑 lint + 测试
```

`ci.sh` 四步的顺序有理由：lint 最快放在最前，测试其次，wheel 与洁净安装放最后 ——
**后两步必须离开源码树**，只有这样才能暴露"源码能跑、装完就废"的问题。

跨 `sdk` 与 `workbench` 的全量门禁在仓库根：

```bash
./scripts/gate.sh              # sdk 四步 + workbench（docs:check/G-COVER → vitest → build）
./scripts/gate.sh sdk          # 只跑 sdk
./scripts/gate.sh workbench    # 只跑 workbench
```

**别指望 pre-commit**：`core.hooksPath` 指向本机全局目录（别的项目装的 lefthook），
lefthook 未装时那个钩子只打印提示并 `exit 0` —— 不跑门禁也能提交。所以“提交前跑什么”
得靠自己：`gate.sh` 是仓库自带的入口，不依赖任何人的全局配置。

复跑历史 spike（不在门禁内）：

```bash
.venv/bin/python -m pytest archive/spike-t15 -q -p no:cacheprovider
```

## 当前实现进度

已实现（全部带测试）：

- `kernel`：`app`、`context`、`settings`、`logging`、`errors`、`module`、`event`、`trace`、`policy`、`graph`、`storage`、`abi`、`scheduler`、`metering`
- `agentkit`：`message`（多模态消息与带版本序列化）、`tool`（Schema 生成 + 参数校验 + 调用封装）、`model`（适配抽象，流式与非流式一套实现）、`agent`（单 agent 定义 + ReAct 循环 + 预算 + 历史窗口）、`engine`（图执行器 + 事件埋点）、`checkpoint`（检查点持久化 + 审批中断 + fencing token）、`stream`（后台执行体 + 断线续推 + 节点级检查点原子提交）、`approval`（多签策略 + 超时结算 + 驳回回退）

未开始：`agentkit/{prompt,state,graph,memory}` 独立包（`engine` 内已有轻量图执行）、`gateway/{ws,permission,tenant,ratelimit,openapi}`、`modules/{plugin,workflow,creative,generation}`。

已落地的 `gateway` 子包：`a2a`、`auth`、`event`、`mcp`、`model`、`tool_bridge`、`jsonrpc`（`auth` 内含限流基础件，独立 `ratelimit` 接入层未做）。
已落地的 `adapters`：`embedding`、`http`、`memory`、`vector`、`session`、`sqlite`。

`modules`：`schedule`（定时任务管理：任务定义持久化 + 执行记录 + 重启恢复）；`app`（多 agent 编排：`app.agent` 图节点 + `app.supervisor` 动态调度 + `app.planner`/`app.aggregate` 任务分解与汇总 + `app.group` 角色协作，四种编排共用 engine 的检查点/流式/审批）。

`gateway`：`tool_bridge`（HTTP 接口 → 工具：白名单策略 + 凭证注入 + 超时/重试 + 六类失败语义 + 观测回调；W-1~W-6 网关最小合格集，限流留待后续）。

## 约束（违反即返工）

| # | 约束 | 原因 |
|---|---|---|
| 1 | **`kernel` 零第三方依赖** | 嵌入式形态要求"无 DB / 无 Redis / 无 fastapi 也能跑"；fastapi 只在 `app` 内函数体惰性 import |
| 2 | **不用模块级/class 级可变状态** | 一进程多 app 隔离的唯一前提。`_app = None`、`_registry = {}` 一律禁止 |
| 3 | **import 零副作用** | 不读 env、不建连接、不建 logger、不写全局——否则污染宿主进程 |
| 4 | **不给密钥类配置设随机或空串默认值** | 空串参与派生等于密钥公开；随机值导致重启即失效 |
| 5 | **不在 `create_app` 里 import 业务模块** | 否则"关掉可选模块仍能启动"无法成立 |
| 6 | **注释只写功能与实现**，不写阶段编号/任务编号/章节号 | 编号会随文档演进失效，且对读者无意义 |
| 7 | **宿主 ABI 只能由 `kernel/abi.py` 的常量决定**，`Settings.abi_version` 只能声明与之一致的值 | 配置若能单方面改，宿主就会"声称支持 2.x 但实际没实现"，插件会误以为可用新接口 |
| 8 | **工具 id 必须带命名空间**（`builtin.*` / `module:<id>.*` / `plugin:<id>.*` / `mcp:<server>.*`），覆盖只能显式 `override` | 无命名空间时内置/模块/插件/MCP 全挤一个平坦名字空间，装插件必然撞名；静默覆写使"谁生效"不可推断 |

## 与根项目的关系

根项目 `pyproject.toml` 的 `[tool.setuptools.packages.find]` 仅 `include = ["core*"]`，不会误打包本目录。
`apexpilot` 这个顶层模块名归本包独占——**根项目不得新增顶层 `apexpilot/` 目录**，否则 `import apexpilot` 会随机命中。

## 文档

- 上手：`sdk/docs/quickstart.md`
- 插件作者自查：`apex contract <插件目录>`（十二项契约检查，全绿才算合规）
- API 参考：`sdk/docs/api/`，**由 `workbench/features/**/*.yaml` 生成**，不再手写第二份：

  ```bash
  cd workbench
  npm run docs:gen     # 重新生成
  npm test             # 含漂移检测，生成物与磁盘不一致会失败
  ```
