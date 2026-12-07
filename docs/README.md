<!-- 本文件由 workbench/scripts/gen-docs.mjs 从 workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# ApexPilot Framework SDK 文档

共 66 项能力，其中 56 项可用或灰度。这份文档**由 manifest 生成**，
不再维护第二份手写清单 —— 想确认某个能力现在什么状态，这里就是准确答案。

## 先看这里

- [快速开始](quickstart.md) —— 从零到一个能跑的 agent，约 5 分钟
- [API 参考总索引](api/index.md) —— 按模块列出全部能力

## 能力总览

| 模块 | 能力数 | 其中可用 |
|---|---|---|
| [agentkit](api/agentkit.md) | 6 | 6 |
| [auth](api/auth.md) | 3 | 3 |
| [cli](api/cli.md) | 2 | 2 |
| [connector](api/connector.md) | 2 | 2 |
| [context](api/context.md) | 1 | 1 |
| [event](api/event.md) | 4 | 4 |
| [gateway](api/gateway.md) | 4 | 4 |
| [kernel](api/kernel.md) | 7 | 7 |
| [knowledge](api/knowledge.md) | 3 | 3 |
| [mcp](api/mcp.md) | 4 | 3 |
| [memory](api/memory.md) | 4 | 4 |
| [model](api/model.md) | 8 | 6 |
| [modules](api/modules.md) | 1 | 1 |
| [non-goals](api/non-goals.md) | 3 | 0 |
| [plugins](api/plugins.md) | 2 | 2 |
| [sandbox](api/sandbox.md) | 2 | 2 |
| [session](api/session.md) | 2 | 2 |
| [vertical](api/vertical.md) | 5 | 0 |
| [workbench](api/workbench.md) | 3 | 1 |

## 状态口径

| 状态 | 含义 | 能不能依赖 |
|---|---|---|
| 可用（`stable`） | 已实现、有测试、实验台可现场验证 | 可以 |
| 灰度（`beta`） | 已实现，接口仍可能调整 | 可以，但留意变更 |
| 开发中（`wip`） | 部分可用，缺关键能力 | 不建议 |
| 规划中（`planned`） | 尚未实现 | 不行 |
| 不支持（`unsupported`） | **明确不做**，由宿主实现或与 SDK 边界不符；理由写在各自的 notDoing 里 | 不要指望 |

状态不是自称：`workbench` 的契约测试会检查「标了可用的功能是否真有可运行面板」，
只知道写 happy path 的条目过不了那道门。

## 怎么更新这份文档

```bash
cd workbench
npm run docs:gen     # 按 features/**/*.yaml 重新生成
npm test             # 含漂移检测：生成物与磁盘不一致会失败
```

`quickstart.md` 是手写的（讲的是上手路径，无法从 manifest 推导），生成器不会覆盖它。
`tutorial/` 下的 17 章同样手写。

### 手写文档由测试守门

生成物靠 `docs:gen` 保证一致，手写部分靠测试保证不自相矛盾。不需要 API key：

```bash
cd sdk
.venv/bin/python -m pytest tests/test_docs_snippets.py -q       # 35 passed
.venv/bin/python -m pytest tests/test_tutorial_acceptance.py -q # 33 passed
```

`test_docs_snippets.py` 检查四件事：

| 检查 | 抓什么 |
|---|---|
| import 可执行 | 文档里每条 `from apexpilot...` 都真导一遍 |
| API 契约 | 文档点名的方法/参数真的存在（防 `SandboxRegistry.get()` 这类） |
| 链接有效 | 每处 `](xxx.md)` 指的文件存在（章节改名后最容易漏） |
| 黑名单 | 曾写错、已修正的 API 用法不许复发 |

它抓不到「完整片段能不能粘了就跑」——那交给 `test_tutorial_acceptance.py`（按章断言
真实行为）和 `examples/ops_assistant/`（端到端样板）。改完手写文档跑一次；
**改完库代码更要跑**：文档说的和代码做的脱钩时，这两个文件会红。
