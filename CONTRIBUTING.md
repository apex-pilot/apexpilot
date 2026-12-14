# 参与开发

这是 ApexPilot Framework 的开发者文档。使用方请看 [README.md](README.md)。

---

## 目录职责与删除后果

删东西之前先看这张表。**`tests/` 和 `workbench/` 不是示例或演示，是门禁的执行体。**

```
├── apexpilot-framework/     # 唯一的发布物：uv build 的输入，pip 安装的对象
│   ├── pyproject.toml       #   核心 dependencies = []；能力型第三方放 extras
│   └── src/apexpilot/       #   全部产品代码
├── workbench/               # 功能试验台（Vue 3 + Vite）—— 能力清单的真相源
│   ├── features/            #   78 份 manifest：每份 = 一项能力的契约
│   ├── guide/               #   说明页数据（刻意不进 features/，否则污染计数）
│   ├── recipes/             #   使用方案（TS 定义，每步绑定真实调用）
│   ├── scripts/             #   gen-docs.mjs（生成 docs）+ coverage.mjs（G-COVER）
│   └── src/                 #   面板本体 + 契约测试（vitest）
├── docs/                    # 文档：tutorial 18 章（手写）+ api/ 与 README.md（生成）
├── tests/                   # 全部测试（111 文件 / 约 3.2 万行）
├── scripts/                 # 门禁：ci.sh + smoke_install.py + deploy_demo.sh
├── examples/                # demo_server（试验台后端）+ 插件示例
├── archive/                 # 可移除区，整体删除无影响
└── pyproject.toml           # 工具配置锚点（ruff / pytest），不是包
```

| 目录 | 作用 | 删了会怎样 |
|---|---|---|
| `apexpilot-framework/` | 唯一的发布物 | 整个项目没了 |
| `workbench/` | **能力清单的真相源**：manifest 声明每项能力的状态、输入输出、错误、用法；`gen-docs.mjs` 据此生成 `docs/`，`coverage.mjs` 校验"声明了就有实现" | 文档与能力清单**同时失去来源**——`docs:check` 的生成链断掉。「哪项能力稳定、哪项是 wip」失去唯一答案，只能靠人手维护（必然漂移）。**它虽然是 JS 工程，但属于 SDK**：manifest 描述的是 SDK 的能力 |
| `tests/` | `ci.sh` 第 2 步，3.2 万行回归保护 | 空收集返回码 5 会让门禁直接失败。**更危险的是**：若有人把 `testpaths` 改空图个"先通过"，wheel 构建与冒烟仍然全绿——门禁看起来过了，行为验证全消失 |
| `scripts/` | `ci.sh` 是四步门禁的唯一入口；`smoke_install.py` 是"装出来的包能不能用"的唯一执行体 | 门禁入口消失。打包漏子包、漏 `py.typed`、依赖漏声明会一路带到用户手里 |
| `examples/` | 试验台后端（`demo_server`）与插件示例 | workbench 全部面板失去后端，`npm test` 里的契约测试仍能过，但线上演示站无法运行 |
| `archive/` | 一次性验证、选型对比、旧实现留档 | **无影响**。不进门禁、不进 wheel、无人 import |

判断某份内容该放哪，只问一句：**删掉它，门禁还能不能挡住回归？** 能挡 → `archive/`；挡不住 → `tests/` 或 `scripts/`。

---

## 跑起来

```bash
uv venv --python 3.11 .venv
uv pip install -e './apexpilot-framework[dev,test]'

./scripts/ci.sh                    # 四步全跑：ruff → pytest → wheel → 洁净安装+冒烟
SKIP_INSTALL=1 ./scripts/ci.sh     # 只跑 lint + 测试
```

`ci.sh` 四步的顺序有理由：lint 最快放最前，测试其次，wheel 与洁净安装放最后——**后两步必须离开源码树**，只有这样才能暴露"源码能跑、装完就废"的问题。

试验台：

```bash
cd workbench
npm ci
npm test                 # vitest：契约测试 + 5 个 manifest/文档一致性测试
npm run docs:gen         # 从 manifest 重新生成 docs/
npm run docs:check       # 只查不改：文档漂移 + G-COVER（能力矩阵 ↔ manifest 双向）
npm run dev              # 起面板（需要先跑 demo_server）
```

跑面板需要后端：

```bash
python3 -m demo_server            # 或 PYTHONPATH=examples python3 -m demo_server
```

**改 manifest 后必须重跑 `npm run docs:gen`**，否则 `docs:check` 判文档过期——生成物是提交进仓库的，漂移在 CI 上是红灯。

---

## 新增一项能力

一份能力 = 一份 manifest + 一个可运行面板。缺前者文档就少一条，缺后者契约测试直接失败。

1. 在 `workbench/features/<模块>/<能力>.yaml` 写 manifest（11 个必填段，`errors` 至少一条）
2. 在 `src/api/<模块>.ts` 加调用封装
3. 在 `src/workbench/testers/registry.ts` 注册 preset（`apiModule` 要写真实路径）
4. 后端在 `examples/demo_server/app.py` 加端点，**真跑 SDK 代码**，不要返回假数据
5. `npm run docs:gen` 重新生成文档
6. `npm run docs:check && npm test` 全绿

状态口径：`stable` / `beta` 必须具备可运行面板（`tester.type` 非 `raw` 且 preset 能在注册表解出）；`planned` 必须**没有**面板。标错会被契约测试拦住。

---

## 约束（违反即返工）

| # | 约束 | 原因 |
|---|---|---|
| 1 | **`kernel` 不 import 上层包** | `kernel` 只定义契约，不依赖 agentkit / gateway / adapters / modules。**第三方库不受此限**：哪一层实现上需要就直接引入；重依赖建议在函数体内惰性 import，别拖慢 `import apexpilot.kernel` |
| 2 | **不用模块级 / class 级可变状态** | 一进程多 app 隔离的唯一前提。`_app = None`、`_registry = {}` 一律禁止 |
| 3 | **import 零副作用** | 不读 env、不建连接、不建 logger、不写全局——否则污染宿主进程 |
| 4 | **不给密钥类配置设随机或空串默认值** | 空串参与派生等于密钥公开；随机值导致重启即失效 |
| 5 | **不在 `create_app` 里 import 业务模块** | 否则"关掉可选模块仍能启动"无法成立 |
| 6 | **注释只写功能与实现**，不写阶段编号 / 任务编号 / 章节号 | 编号会随文档演进失效，对读者无意义 |
| 7 | **宿主 ABI 只能由 `kernel/abi.py` 的常量决定** | 配置若能单方面改，宿主就会"声称支持 2.x 但实际没实现"，插件会误以为可用新接口 |
| 8 | **工具 id 必须带命名空间**（`builtin.*` / `module:<id>.*` / `plugin:<id>.*` / `mcp:<server>.*`），覆盖只能显式 `override` | 无命名空间时装插件必然撞名，静默覆写使"谁生效"不可推断 |
| 9 | **能力清单只认 `workbench/features/**/*.yaml`**，`docs/` 由它生成，禁止手写第二份 | 两处各写一份必然漂移；生成物 + `docs:check` 是唯一能自动挡住漂移的形态 |

---

## 提交流程

1. `./scripts/ci.sh` 全绿（不是"改了的那部分绿"，是全绿）
2. 改了 manifest 的，确认已跑 `npm run docs:gen` 并把生成物一起提交
3. 新增能力的，确认 `npm test` 与 `npm run docs:check` 都过

**别指望 pre-commit**：`core.hooksPath` 可能指向本机全局目录，钩子没装时只打印提示并 `exit 0`——不跑门禁也能提交。门禁要靠自己跑。

---

## 部署演示站

线上站点（workbench + demo_server）用 `scripts/deploy_demo.sh` 更新，它自己会先跑门禁。详见脚本头部注释。

演示站以 `APEX_DEMO_READONLY=1` 运行：插件安装、子进程探测、模型配置写入等有副作用的端点返回 403 说明。本地开发不设该变量，行为完全不变。
