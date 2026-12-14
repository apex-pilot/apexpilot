# SDK 代码质量审查报告：健壮性 / 可用性 / 规范性

- **审查对象**：`sdk/apexpilot-framework/src/apexpilot`（247 个源文件、48,822 行，含 `tests/` 2559 个用例）
- **审查范围与重点**：`健壮性`（错误处理、并发、资源、超时、持久化）、`可用性`（公开 API 契约是否言行一致、CLI 与文档可用性）、`规范性`（异常体系、类型标注、lint 基线、目录与文档一致性）
- **审查日期**：2026-12-11
- **审查方式**：静态工具扫描（ruff / mypy / 自定义 AST 扫描）+ 关键路径人工通读 + **实机复现验证**（脚本实测，非纸面推断）
- **结论**：**整体质量高，可以继续迭代上线；存在 1 个 Critical、4 个 Major，建议在下次发版前处理**

> **依赖口径变更（2026-12-14）**：本报告记录的是 2026-12-11 当时的审查结论，其中涉及「第三方依赖约束」的表述反映**当时的项目规则**。
> 该规则已于 2026-12-14 废止 —— 框架各层实现上如需要，**均可直接引入第三方库**，不再限制 kernel / agentkit 的第三方 import。
> 对应的可执行校验（`apex doctor` 的内核纯度检查、`tests/test_agentkit_deps.py` 的第三方禁令、CI 中 `dependencies == []` 的独立断言）已随之移除。
> 下文涉及该约束的记载保留原貌并加「当时」限定，仅作历史留痕，**不作为现行规则引用**。

---

## 概览

这是本仓库里质量最好的一块代码：当时的第三方依赖约束确实守住了，测试全绿且覆盖率 93%，安全原语（签名、JWT、路径穿越）写法正确，两个"最容易写错的地方"（MCP 传输阻塞事件循环、SSE 关闭死锁）都用工程手段解决了。

问题集中在**「API 表面承诺」与「实际行为」的落差**上——不是逻辑写错，而是文档/签名说了一件事、运行时做的是另一件：`timeout` 参数对同步工具不生效、`except ApexPilotError` 兜不住十四个模块的异常、`save` 文档说"交由调用方告警"但没有任何可观测出口、`apex version` 报的版本号与 PyPI 上的不一致。这类问题的共同代价是**把排查成本转嫁给使用者**。

---

## 问题汇总

| 统计 | 数量 |
| --- | --- |
| Blocker | 0 |
| Critical | 1 |
| Major | 4 |
| Minor | 6 |
| Nit | 3 |

---

## 问题清单

| # | 位置（文件:行号） | 级别 | 问题 | 影响 / 触发条件 | 建议修复 |
| --- | --- | --- | --- | --- | --- |
| 1 | `agentkit/tool.py:542-566`（`ToolSpec.ainvoke` / `_call`） | **Critical** | `timeout` 对**同步**工具完全无效，且同步工具直接在事件循环里调用。实测：`timeout=0.1s` 的同步工具（`time.sleep(1)`）实际耗时 **1.01s** 并返回 `ok=True`——超时既未触发也未报错 | 宿主最常见的写法是把 `requests.post` / 同步 SDK 包成工具（README 与 `adapters/embedding/sync_adapter.py` 都在鼓励"同步实现直接接入"）。此时 ① `timeout` 形同虚设（承诺了却不生效）；② 一次慢调用会**阻塞整个事件循环**——多租户 / 多会话并部署下，所有会话一起卡住 | 把"是否丢线程池"与 `timeout` 一起在**构造期定型**：`from_function`/`from_schema` 用 `inspect.iscoroutinefunction` 判定，同步工具走 `asyncio.to_thread`。现有 `_invoker: _Invoker` 字段就是现成的落点（符合项目「不打补丁、构造期定型」的规范）。若不打算支持同步工具的 timeout，则应**在构造期显式拒绝**（或文档里删掉该参数的承诺），不要留"看起来能生效"的表面 |
| 2 | `kernel/errors.py`（docstring）vs 14 处模块级基类 | **Major** | 异常基类**名义唯一、实际有 15 个**。`kernel/errors.py` 明写"异常基类只有一个，使用方可 `except ApexPilotError` 统一兜"，但实测下列基类**都不继承** `ApexPilotError`：`ToolError`(agentkit/tool.py:54)、`ModelError`(agentkit/model.py:48)、`AgentError`(agentkit/agent.py:50)、`EngineError`、`CheckpointError`、`StreamError`、`ApprovalError`、`MCPError`、`KnowledgeError`、`ConnectorError`、`BridgeError`、`AuthError`、`A2AError`、`ModelGatewayError`。只有 `TenantError`、`ScheduleError`、`ModuleError` 等少数继承 | 宿主按文档写 `except ApexPilotError` 会**漏接 14 个模块的错误**，且是"上线后才发现"的漏接（异常穿透到宿主进程）。跨模块错误处理被迫枚举十余个基类 | 让全部模块级错误基类继承 `ApexPilotError`（多继承保留原语义，如 `class ToolError(ApexPilotError, ValueError)`，与 `SettingsError` 的写法一致）。`kernel` 不能反向依赖 `agentkit`，把 `ApexPilotError` 放到一个不引入第三方依赖的公共位置由各层 import 即可（`kernel/errors.py` 当时不依赖任何第三方库，直接 import 即可，`gateway/tenant` 已经这么做） |
| 3 | `kernel/memory.py:57` | **Major** | `class MemoryError(Exception)` **遮蔽内置 `MemoryError`**，且被 `apexpilot/kernel/__init__.py` 导出（在 `__all__` 里）。实测 `apexpilot.kernel.MemoryError is builtins.MemoryError == False` | ① 使用方若写 `from apexpilot.kernel import *` 或同模块内 `except MemoryError`，捕获的是**业务记忆错误**而不是内存耗尽——"OOM 被静默当成业务异常处理"或反之；② 这是全 SDK 唯一一处内置名遮蔽（已全量扫描确认） | 改名为 `MemoryStoreError` / `MemoryConflictError`；若必须保留兼容名，至少在 `__all__` 里**不导出**、并在 docstring 里显式警告遮蔽风险 |
| 4 | `agentkit/checkpoint/json_file.py:71`（写）与 `:100-107`（`load_all` 容错） | **Major** | **非原子写 + 损坏静默丢弃**。`save()` 直接 `open(path, "w")` 写目标文件（无 tmp + `os.replace`）；进程/断电中断即留下半截 JSON。而 `load_all()` 对损坏文件的处理是 `except (OSError, ValueError, TypeError): continue`——**静默跳过、无返回、无回调**。同时 docstring 声称"失败不抛出，交由调用方决定是否告警"，但 `save()` 既不抛异常也无返回值/`on_error` 参数，调用方**没有任何途径**知道失败了 | 检查点文件是本类唯一产物，"崩溃 → 检查点静默丢失 → 会话从更早状态恢复"是最难查的一类数据一致性问题。对照 `kernel/blob_store.py:237` 已采用 tmp + rename 的正确写法 | ① `save()` 改为写临时文件后 `os.replace`（同目录，保证原子）；② `load_all()` 把坏文件收集成 `errors` 返回（或接受 `on_error` 回调），让宿主能告警；③ docstring 与实现对齐 |
| 5 | `apexpilot/__init__.py:14` vs `apexpilot-framework/pyproject.toml` | **Major** | **版本号漂移**：`__version__ = "0.1.0"`，而 `pyproject.toml` 是 `version = "0.1.1"`（`egg-info/PKG-INFO` 亦为 0.1.1）。实测 `apex version` 输出 `apexpilot-framework 0.1.0`，`apex doctor` 的「包可导入」项也报 `apexpilot 0.1.0` | 用户报障时提供的版本号与发布物不符（少报一个补丁版本）；`apex doctor` 的自检结论"版本信息"不可信；发版流程里没有把版本号收敛到单一来源 | 单一来源：优先 `importlib.metadata.version("apexpilot-framework")`，取不到（源码目录直跑）再 fallback 常量；并在 CI 里加一条"包内版本 == pyproject 版本"的断言 |
| 6 | `agentkit/agent.py:447` | Minor | `asyncio.gather(*(self._run_one(call) ...))` **未传 `return_exceptions=True`**。`_run_one` 只保证收敛 `ToolError`（由 `spec.ainvoke` 内部捕获）与 `SandboxError`；宿主自定义 sandbox / 工具抛出的**非约定异常**会从 gather 冒出 | 一批并发工具调用里，一个非常规异常会取消其余兄弟调用，且**已经成功的调用结果一并丢失**（历史里回填的是整轮失败） | `gather(..., return_exceptions=True)`，再逐项把异常归一化成 `ToolResult(ok=False, ...)`，保持"工具失败不中断循环"这条既有语义 |
| 7 | 全仓（`mypy` 123 errors / 53 files） | Minor | 包声明了 `py.typed` 与 `Typing :: Typed` classifier，即**对外承诺类型正确**，但 `mypy` 有 123 个错误。其中会**直接误导使用方**的几条：`modules/memory/service.py:222`（`MemoryService.list` 作为类型使用，方法名遮蔽内置 `list`）、`agentkit/engine/arunner.py:104,121`（异步 runner 的字段仍标注同步 `CheckpointStore`，类型层面上"await 了一个同步方法"）、`gateway/model/resilience.py:174,177`（`Returning Any from float`，未校验的 `retry_after` 转换）、`agentkit/stream/session.py:130`（`# type: ignore[misc] - 说明文字` 语法非法，`[syntax]`，**该 ignore 实际没生效**）、`agentkit/engine/runner.py:680`（lambda 闭包里 `self._control` 未做 None 收窄） | 宿主在自己的 CI 里跑 mypy 会把这个包的存量错误当成"自己的问题"；`py.typed` 反而成了负资产 | CI 增加 mypy gate（可先 `--exclude` 存量、按模块逐步收敛，与项目"改到哪个模块顺手清哪个模块"的策略一致）；优先修 `[syntax]`/`[valid-type]` 这类"标注本身就是错的" |
| 8 | 全仓（`ruff`） | Minor | `ruff check` 5 个错误：4× `E501`（超 100 列）+ 1× `I001`（import 未排序，可 `--fix`） | 与 `sdk/pyproject.toml` 里配置的 lint 基线不符；若 CI 未跑 ruff，基线会持续腐化 | 直接 `ruff check --fix` + 手工折 4 行；确认 `.github/workflows/ci.yml` 里确实跑了 ruff |
| 9 | `apexpilot/modules/__init__.py`；`apexpilot/gateway/__init__.py`；`apexpilot/adapters/__init__.py` | Minor | 子包 `__all__` 策略不统一：`modules` 完全没有 `__all__`；`gateway` / `adapters` 的 `__all__` 是**空元组**（即"无公开 API"），但 README 又指导用户 `from apexpilot.gateway.tool_bridge import ...`（其余子包 `kernel` 188 项、`agentkit` 137 项都齐备） | 使用者无法从 `__all__` 判断"哪些是稳定 API、哪些是内部件"；IDE/`import *` 行为不一致 | 给 `modules` 补 `__all__`；`gateway`/`adapters` 若有意"不承诺子模块稳定"，应在 docstring 里写明这条口径，而不是靠空元组暗示 |
| 10 | `apexpilot/`（无 `__main__.py`） | Minor | `python -m apexpilot` 与 `python -m apexpilot.cli` 均不可用（实测报 `No module named apexpilot.__main__`）。但项目支持"未安装、直接 `PYTHONPATH` 跑测试"的用法，此路径下没有 console script 可调，只能写 `from apexpilot.cli import main` 样板代码 | 源码目录直接试用（README 明确支持的场景）多一步样板；与 `apex doctor` 自检项"安装形态：从源码目录加载"所暗示的用法不对称 | 加一个 3 行的 `cli/__main__.py`（`from . import main; raise SystemExit(main())`），成本极低 |
| 11 | `agentkit/mcp/sse.py:120` | Minor | SSE 长连接 `urlopen(request, timeout=None)`：**建连阶段无超时**。虽然 `start()` 有 `asyncio.wait_for(self._ready, timeout=30)` 兜底，但读线程会永久阻塞在 `urlopen` 里（`self._response` 尚未赋值，`close()` 的 `_interrupt` 无事可做）→ **每个连不上的端点泄漏一个常驻线程**（daemon，进程退出才回收） | 网络黑洞/防火墙丢包场景（企业内网常见）下反复重连会持续累积线程。注释说明了"长连接不能设 socket 超时"（正确），但**建连与传输是两段**，可分开处理 | 建连用 `timeout=self._timeout`，连上后 `response.fp.raw._sock.settimeout(None)` 再进入长读循环（或改用 `socket.create_connection(timeout=...)` 建连） |
| 12 | `agentkit/tool.py:52` `ToolSpec.__getattr__` 代理白名单 | Nit | 代理属性用 `getattr(..., item, None)`，属性存在但值为 `None` 时会**静默返回 `None` 而不是抛 `AttributeError`** | 极小；与 docstring 承诺的"其余属性照常抛 AttributeError"略有出入 | 用哨兵值区分"不存在"与"存在但为 None" |
| 13 | `apexpilot/kernel/__init__.py`（452 行、188 个导出名） | Nit | 单一 `__init__` 承载 188 个 `__all__` 条目，且把 20+ 个能力件的类型一次性 import 进来（`import apexpilot.kernel` 的成本 ≈ 全部内核模块） | 冷启动略重；`kernel` 的公开面大到难以一眼看清"哪些是主干、哪些是可选能力件"（docstring 其实已经分层说明，属于文档补救） | 可选：把能力件（审计/指标/RBAC/调度…）收进 `apexpilot.kernel.extras` 之类的子命名空间，主干只留 `create_app`/`App`/`Settings`/`AppContext`/`errors` |
| 14 | `sdk/docs/`（无 CHANGELOG） | Nit | SDK 目录有 `README.md` / `CONTRIBUTING.md` / `LICENSE` / `docs/tutorial` / `docs/api`（94 份 manifest 生成），但**没有 CHANGELOG**；`docs/README.md` 里列了 `beta`（灰度）状态的 5 项能力，说明接口仍会变 | 使用方无法判断"从 0.1.0 升到 0.1.1 会不会破坏我" | 加 `CHANGELOG.md`（Keep a Changelog 格式），至少记录 ABI/Beta 能力的状态变化 |

---

## 必须修复项

1. **#1 同步工具的 `timeout` 与事件循环阻塞**（Critical）——这是本报告唯一会让**生产现场整体卡死**的问题，且触发条件（工具里写同步 HTTP 调用）是最常见的写法。
2. **#2 异常基类统一**（Major）——不改就等于 README/`kernel/errors.py` 的文档是错的，且宿主漏接异常属线上事故。
3. **#3 `MemoryError` 遮蔽内置异常**（Major）——改名成本极低，收益是消除一类"看起来对、实际捕错"的隐患。
4. **#4 检查点文件原子写 + 损坏可观测**（Major）——数据一致性问题的排查成本远高于修复成本。

## 建议项

1. **#5** 版本号收敛单一来源（可在 CI 加断言）。
2. **#6** `gather` 加 `return_exceptions=True` 并归一到 `ToolResult`。
3. **#7** CI 接入 mypy gate，先修 `[syntax]` / `[valid-type]` 两条"标注本身错"的。
4. **#8** `ruff --fix` + 确认 CI 有 lint 步骤。
5. **#9～#11** 补齐 `__all__` 口径、加 `cli/__main__.py`、SSE 建连超时。
6. **#12～#14** 视排期处理。

---

## 已检查维度

- [x] 正确性：核心链路（`Agent._drive` 循环、工具执行、`Runner` 节点提交、`RetryPolicy`、`UrlSigner.verify`、JWT `verify`）逐段通读 + 实机验证
- [x] 安全：签名/JWT 比对、`alg=none` 拒绝、路径穿越（`archive.safe_extract`、`json_file._safe_segment`）、`eval/exec/shell=True/pickle.loads` 全量 grep（**均为 0 命中**）、RBAC/审计/RBAC 循环检测
- [x] 性能：事件循环阻塞点（MCP 三种传输均已用工作线程 + `call_soon_threadsafe`，**唯一例外见 #1**）、缓存边界（`max_entries` 512 + TTL 淘汰齐全）、`asyncio.create_task` 引用持有（`mcp/client._spawn` 正确持有并从 `self._tasks` 摘除）、文件句柄 `with` 管理
- [x] 可维护性：抽查最大文件（`adapters/http/middleware.py` 1155 行——分层中间件 + 幂等体上限 64KB，结构清晰）、`__all__` 一致性（脚本校验）、内置名遮蔽（全量扫描）、无 `TODO/FIXME/XXX` 残留、无裸 `except:`
- [x] 测试：**2558 passed / 2 skipped / 30.65s**；覆盖率 **93%**（42,322 语句 / 2,924 未覆盖）。薄弱面：`agentkit/engine/config_schema.py` 63%、`arunner.py` 73%、`engine/registry.py` 74%、`sandbox/egress.py` 81%

---

## 疑似问题（需确认）

| # | 位置 | 描述 | 需确认的原因 |
| --- | --- | --- | --- |
| A | `agentkit/engine/arunner.py:104,121` | `await self._checkpoints.save(...)` / `stem` 的 `await` 在类型层面不成立（`save` 标注为同步） | 运行时由 `_require_async_store()` 在**构造期**校验"是协程函数"兜住了，故**不是**运行时 bug；但类型标注与真实契约不符，会在宿主侧 mypy 报错。需确认是"有意宽松（Any 存储）"还是"标注漏改" |
| B | `gateway/model/resilience.py:174,177` | `delay_for` 里 `float(retry_after)` 未做异常保护，mypy 报 `Returning Any from float` | 若 `retry_after` 来自供应商响应头解析（不可信输入），传入 `"abc"` 会抛 `ValueError` 打断重试流程。需确认上游是否已保证是数字 |
| C | `kernel/__init__.py` 188 个导出名 | 是否为**对外承诺**的稳定面（影响"能不能删/改名"的判据） | 需要维护者确认口径；这决定了 #13 能否按建议调整 |

---

## 备注（做得好的地方，建议保持）

1. **当时的第三方依赖约束是真的**：自定义 AST 扫描 247 个源文件，**唯一**一处模块级第三方 import 是 `gateway/tool_bridge/admin_fastapi.py` 的 `fastapi`——README 已显式说明该文件"只从子模块导出"，口径与实现一致；`apex doctor` 中当时的「kernel 零第三方 import」自检通过（该自检已于 2026-12-14 随规则废止一并移除）。
2. **安全原语写法正确**：`UrlSigner.verify` 先挡长度再用 `hmac.compare_digest`（`kernel/signed_url.py:187-190`）；`TokenManager.verify` 拒绝非 HS256 并校验 `exp`+leeway（`gateway/auth/token.py:121,131,150`）。
3. **两个经典并发坑都避开了**：`agentkit/mcp/sse.py:178-193` 用 `sock.shutdown` 唤醒读线程（注释记录了"直接 close 会与读线程抢 BufferedReader 锁 → macOS 必现死锁"的实测结论，并已有一条测试守着）；`mcp/http_stream.py` 逐行逐事件推送，避免"等流关闭才返回"的假死。
4. **构造期 fail-fast 贯彻到位**：`RetryPolicy.__post_init__` 拒绝"负 max_attempts / base>max / 拼错的分类名"，`Agent.__post_init__` 拒绝工具扁平名撞车与矛盾的记忆窗口，`_require_async_store` 拒绝同步 store——都是"上线后才发现"的类型，全部提前到构造期。
5. **可用性实测通过**：`apex init .` → `apex plugin new user_profile` → `apex contract ./user_profile` 端到端跑通（12 项契约检查全绿，生成的插件含 manifest + 装配入口 + 自带契约测试）；README 首页示例实跑输出 `a-5717fd0cbbee b-b99f83cfe6ce`；`docs/README.md` 的 94 项能力与 `workbench/features/**/*.yaml` 的 **94 个文件一一对应**（生成式文档没有出现手写清单漂移）。
6. **注释质量高**：绝大多数解释的是"为什么这么做"（例如 `openai_compat._lines` 里"必须 yield from，否则表现为模型沉默而不是报错"），且不含 `P0/P1/边界` 这类过程管理术语（符合项目注释规范）。**注**：`docs/实施/` 下大量文档已被删除（见 `git status`），若其中是注释里 `§x-x` 追溯链接的目标，需一并核对链接是否失效。
