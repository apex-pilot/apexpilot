<!-- 本文件由 sdk/workbench/scripts/gen-docs.mjs 从 sdk/workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# API 参考（总索引）

共 94 项能力，覆盖 17 个模块。按模块查看明细：

- [agentkit](agentkit.md)（19 项）
- [auth](auth.md)（3 项）
- [cli](cli.md)（2 项）
- [connector](connector.md)（2 项）
- [context](context.md)（1 项）
- [event](event.md)（4 项）
- [gateway](gateway.md)（7 项）
- [kernel](kernel.md)（12 项）
- [knowledge](knowledge.md)（6 项）
- [mcp](mcp.md)（6 项）
- [memory](memory.md)（5 项）
- [model](model.md)（17 项）
- [modules](modules.md)（2 项）
- [plugins](plugins.md)（2 项）
- [sandbox](sandbox.md)（3 项）
- [session](session.md)（2 项）
- [workbench](workbench.md)（1 项）

## 全部能力

| 模块 | 功能 | 状态 | 一句话 |
|---|---|---|---|
| [agentkit](agentkit.md) | 单 Agent 运行 | 可用 | 给定角色设定、模型与工具集，跑一轮 ReAct 循环：问模型 → 执行工具 → 回填结果 → 再问，直到模型给出不含工具调用的答复，或撞上 `max_steps` 预算。轨迹里每一步都可观察（`model_start` / `tool_call` / `tool_result` / `text_delta` / `step_end` / `final`）。 |
| [agentkit](agentkit.md) | 人工审批与检查点中断恢复 | 可用 | 执行到敏感节点时抛 NodeInterrupt 落下检查点与待审批记录；批准后带 fencing token 从检查点恢复，同一条审批第二次恢复必须被拒。响应里给出 side_effects.commit_executions（副作用实际执行次数）与 resume_again.rejected。 |
| [agentkit](agentkit.md) | 审批策略与多签（同步 / 异步服务） | 可用 | ApprovalPolicy 描述「等谁、等几个、超时怎么办、驳回后去哪」：assignees（可审批人）、 mode（any / all / quorum）、required、timeout_seconds、on_timeout（approve / reject / expire）、 on_reject（abort / retry）。ApprovalService 与 AsyncApprovalService 把票聚合成状态跃迁并 负责超时结算；AsyncSqlApprovalStore / SqlApprovalStore 把策略与票落到关系库—— 查重与插入合并成一条语句，同一身份不可能投进两票。  |
| [agentkit](agentkit.md) | 上下文压缩（失败降级） | 可用 | 历史超过阈值时，把最早的一段对话压成**一条摘要**再发给模型；最近几条保留原文。摘要失败（超时 / 供应商 500 / 返回空）一律降级为截断，调用方永远拿到一个可用的历史。 |
| [agentkit](agentkit.md) | 异步节点与 AsyncEngine | 可用 | 接口 AsyncEngine.arun() 是 Engine.run() 的协程版：节点以 `await` 调用，`async def` 与普通函数都能注册（先看返回值是否 awaitable，再决定 await 不 await）。同步引擎跑同一个 `async def` 节点**不报错**——它拿到的是一个协程对象，当成状态更新继续往下走，最终算出一个错答案，唯一的信号是一条 `RuntimeWarning`（coroutine ... was never awaited）。 |
| [agentkit](agentkit.md) | 异步检查点存储 | 可用 | 异步宿主（SQLAlchemy async engine 那类）的库访问是 `await` 的。AsyncEngine 只接受异步检查点存储（`AsyncCheckpointStore` / `AsyncInterruptStore`，含内存与 SQL 两套实现），类型不对在**构造期**报 `EngineError`；`node_checkpoints=True` 才按节点写版本，默认不写。 |
| [agentkit](agentkit.md) | 引擎执行期发业务事件 | 可用 | 执行期间把 sink 放进上下文，节点与工具调 `emit(event_type, payload)` 就能发事件，返回值是 sink 给的 offset（`-1` 表示没有 sink 或 sink 抛了异常）。事件类型不限于引擎自己会发的那 9 种——`tool_started` / `llm_call` / `view` 这类业务事件走同一条通道。 |
| [agentkit](agentkit.md) | 运行时上下文（不进检查点的外部依赖） | 可用 | 参数 run(runtime={...}) 把「这次运行才成立的外部依赖」（数据库连接、模型客户端、会话对象、取消句柄）放进上下文，节点用 `runtime_get(key, default)` 取；缺省返回 `None` 而不是抛错。它**不进 state、不进检查点**，恢复时要重新传。 |
| [agentkit](agentkit.md) | 提示词模板、少样本与系统提示预算 | 可用 | 提示词模板（只替换声明过的变量，未声明的花括号原样保留，避免 JSON 示例被 str.format 破坏）、少样本消息序列（user/assistant 成对，不拼成一段文本）、系统提示字符预算（超预算时优先退到句子/段落边界，退得太多就硬截，并带「已截断」标记）。 |
| [agentkit](agentkit.md) | 检索式注入（按 query 捞原话） | 可用 | 从早期历史里按 query 捞出最相关的几条**原话**，拼成一条可插入的消息（带「【相关历史片段】」前缀）。默认用字符 bigram 覆盖率打分，只用标准库；要向量相似度就注入自己的 `scorer`。 |
| [agentkit](agentkit.md) | 执行重放（模型响应 tape） | 可用 | 把一次模型调用的完整响应录成 tape（单文件 JSON，按请求内容哈希索引），之后用**同一份请求**放回来，逐 chunk 一致。`record` 打真实模型并落盘，`replay` 的 provider 是 `None`——回放这条路径上没有任何供应商可打，所以 CI 里不需要 API key。 |
| [agentkit](agentkit.md) | 工具调用序列对比（执行重放的 A 层） | 可用 | 同输入跑两遍，比**模型的工具调用序列**——还是不是按原来的顺序调同样的工具、传同样的参数。基准可以从 tape 里直接读（`tool_sequence_from_chunks`），也可以来自上一次真实执行（`tool_sequence` 读 `AgentEvent` 流）。结论给一个布尔，证据给「首个分歧在第几位、哪种形态、参数路径从什么变成了什么」。 |
| [agentkit](agentkit.md) | 后台执行与事件级断线续推 | 可用 | 把一次执行的每个节点事件（RUN_START / NODE_START / NODE_END / NODE_ERROR / INTERRUPT / RESUME / RUN_END）按 seq 写进 ExecutionStore，客户端带 Last-Event-ID 重连时从断点接着收，而不是从头重放一遍。 |
| [agentkit](agentkit.md) | 结构化输出（三级降级） | 可用 | 用 ResponseFormat 声明 JSON Schema，StructuredRunner 按 json_schema → json_object → 提示词兜底三级链拿到结构化结果；失败时带原文和走了哪条路（via / repairs）返回，不静默吞掉。 |
| [agentkit](agentkit.md) | 手写 Schema 的工具接入 | 可用 | 宿主已有的工具常是「schema 手写在注册表里、handler 只收一个 params dict」。`ToolSpec.from_schema(fn, id=, parameters=, pass_params=True)` 让它们直接接进来，不必改写签名。对照的是 `from_function` 从类型注解推导：注解是裸 dict 时构造期报 `UnsupportedTypeError`，是 `dict[str, Any]` 时 schema 里只有 params 一个字段、模型看不到真正的参数。 |
| [agentkit](agentkit.md) | 工具参数凑齐即产出 | 可用 | OpenAI 兼容适配器解析 SSE 时，某个工具调用的参数一旦能 `json.loads` 成功就单独产出一片 `ModelChunk(delta_tool_calls=...)`，不等整个响应写完；末尾只补还没产出的（参数始终不完整的走 `__raw_arguments__` 兑底）。 |
| [agentkit](agentkit.md) | 工具定义与参数校验 | 可用 | 用 @tool 装饰器把 Python 函数变成工具，自动生成 JSON Schema 并按 Schema 校验模型传来的参数。 |
| [agentkit](agentkit.md) | 工具分层下发 | 可用 | 把完整工具清单转成三层形状：常驻（完整 schema）、延迟（仍在 tools 数组里，但 input_schema 换空壳、description 截断并追「需先查参数」标记）、已激活（被检索过的升级回完整 schema）。入口 `apply_tiers(tools, policy=, activated=)`，返回分层后的清单与延迟名单；下发前必须 `strip_internal` 清掉内部字段。 |
| [agentkit](agentkit.md) | 引擎事件自动配对成 trace span | 可用 | 一个 EventSink 实现：收到 run_start / node_start / node_end / node_error / run_end 时自动开合 Span，跑完就能拿到一棵完整 span 树。 |
| [auth](auth.md) | 签发开发令牌 | 可用 | 用 sub / tenant / scopes 换一张 HS256 JWT，签发成功后写入试验台登录态，后续所有面板自动带上。 |
| [auth](auth.md) | 用量汇总 | 可用 | 读 /usage，展示按路由聚合的调用次数、失败数、token 消耗与总耗时。 |
| [auth](auth.md) | 查询当前身份 | 可用 | 带着当前登录态调 /auth/whoami，把服务端认出来的 subject / tenant / scopes 原样显示。认证入口有同步与异步两个：宿主校验要查库（会话撤销、用户状态、角色变更）时用 AsyncAuthGateway + AsyncTokenVerifier，判定顺序与同步版逐条一致（无凭证先过 IP 限流 → 验签 → 按 sub 限流）。 |
| [cli](cli.md) | 命令行 apex | 可用 | 一条命令完成版本查看、环境自检、最小项目生成与插件脚手架生成。 |
| [cli](cli.md) | 插件契约检查 | 可用 | 对着一个插件目录跑完十余项契约检查：manifest 是否合法、ABI 是否兼容、register 能否装配、工具命名与描述是否合规。 |
| [connector](connector.md) | 出站投递与熔断 | 可用 | 按通道投递一条消息。对方连续失败到阈值就**熔断**：之后一段时间内直接拒绝（`circuit_open`，`attempts=0`），到期放一个探针试探，成功即恢复。凭证在投递前由 `CredentialProvider` 现取，不进消息体。 |
| [connector](connector.md) | 入站幂等 | 可用 | 把外部通道的一条消息收成统一模型，并按 `(channel, external_id)` 去重。同一个 id 再投一次返回 `duplicate=true`，HTTP 仍是 200。 |
| [context](context.md) | 上下文组装（预算与优先级） | 可用 | 按 token 预算与优先级把系统提示、工具 schema、召回的记忆/知识、历史对话拼成一次调用的输入；输出一份台账，逐层说明「保留 / 裁剪 / 整条丢弃」。 |
| [event](event.md) | 事件发布 | 可用 | 往事件总线发一条事件，返回它在网关里的全局 `offset` 与 `replay` 能力。发布走的是**同一条**经过白名单校验、租户注入与统计的路，而不是绕过网关直接写总线。 |
| [event](event.md) | 网关统计 | 可用 | 读事件网关的累计计数：订阅者数、已投递、观测类丢弃、领域类断开、白名单拒绝，以及 `replay` 是否可用。 |
| [event](event.md) | 事件订阅（真 SSE） | 可用 | 把事件总线上的事件以 `text/event-stream` **边发生边推**。每帧带 `id:`（事件的全局 offset），客户端把它当 `Last-Event-ID` 回传即可从断开处接着读；不配存储时如实降级（响应头 `x-event-replay=none`，帧里没有 `id:`）。 |
| [event](event.md) | 事件 WebSocket 推送 | 可用 | 事件订阅的第二条传输：WS 连接上用首帧（或 query）声明 topics 与 resume_from，服务端先补课再实时推送，帧里的 seq 与 SSE 的 id 完全一致。 |
| [gateway](gateway.md) | A2A 智能体间协议（服务端） | 可用 | 让别的智能体来调你——`AgentCard` 声明能力（skills / 输入输出模态 / 是否支持流式），`message/send` 建任务，`tasks/get` 查状态，`tasks/cancel` 取消。任务走六态状态机（submitted / working / input-required / completed / failed / canceled），`input-required` 用来向调用方要补充信息。三个方法都是标准 JSON-RPC 2.0，复用与 MCP 同一份信封实现。 |
| [gateway](gateway.md) | 幂等（同键只执行一次） | 可用 | 带 `Idempotency-Key` 头的写请求（POST/PUT/PATCH）在进程内只执行一次：首个请求执行并缓存结果，后续同键请求直接重放，响应头标 `x-idempotent-replay: true`。并发同键的后来者等首个结果；等不到回 409 而不是再执行一遍。 |
| [gateway](gateway.md) | 中间件链（10 层固定序） | 可用 | 十条槽位按 ADR-008 固定顺序装配：Trace / SubdomainPreview（留槽）/ CORS / Idempotency / Identity / TenantContext / QuotaMeter / RateLimit / Audit / UnifiedResponse。没装的槽位直接跳过，装了的层顺序不可能被传入顺序改掉。 |
| [gateway](gateway.md) | 限流接入层（分路由令牌桶） | 可用 | 可替换桶存储的令牌桶限流器，按路由与方法配规则、按主体分桶，返回放行与否、剩余额度与重试等待时间。挂在十层中间件链的 RateLimit 槽位上。存储与判定各有同步与异步两份：宿主用 redis.asyncio 这类异步客户端时走 AsyncBucketStore + AsyncRateLimitService，规则选择与键计算两份共用同一实现。 |
| [gateway](gateway.md) | 多租户接入层（解析 / 目录 / 隔离前缀） | 可用 | 从凭证、请求头或域名解析租户，查租户目录校验状态与套餐，再给出 isolated/shared 两种拓扑下的隔离分域键。挂在中间件链的 TenantContext 槽位。目录有同步与异步两份：宿主查关系库时用 AsyncTenantService + AsyncTenantStore，解析优先级与「存在/在服务」的判定两份共用，不会给出两种答案。 |
| [gateway](gateway.md) | HTTP 接口转工具（ToolBridge） | 可用 | 把一个已有 HTTP 接口描述成 ToolSpec 交给 Agent：主机白名单、凭证注入、超时重试、响应裁剪四件事在这一层统一处理，最终产物与 @tool / MCP 工具形状一致。 |
| [gateway](gateway.md) | 统一响应封装 | 可用 | 纯 ASGI 中间件把业务返回与异常包成 `{"code","message","data","trace_id"}`；`text/event-stream` 与多分片响应原样透传，不改写一个字节。只包 `paths` 显式点名的路径。 |
| [kernel](kernel.md) | 应用工厂与生命周期 | 可用 | create_app(Settings) 构建一个 app 实例，startup/shutdown 管理生命周期；不启动端口、不连库、不读环境变量。 |
| [kernel](kernel.md) | 审计事件契约 | 可用 | AuditEvent + AuditSink 协议 + 十个必发触发点（REQUIRED_ACTIONS）。SDK 只出契约与触发点，落库表、保留期、查询接口全部由宿主实现；写入失败只累加 dropped，不影响业务。 |
| [kernel](kernel.md) | 会话账本（消息只追加 + 游标翻页） | 可用 | ChatStore / AsyncChatStore 两个协议：建会话、查会话、列会话、追加消息、按 after_seq 翻页。 消息只追加不修改——没有 update_message / delete_message，历史是证据。 InMemoryChatStore / AsyncInMemoryChatStore 是只用标准库参考实现（异步版包装同步版， 校验与序号分配只写一份）。  |
| [kernel](kernel.md) | 多实例隔离 | 可用 | 同进程内两个 app 的事件总线、工具注册表、策略、任务队列、模型缓存、模块清单各自独立，互不可见。 |
| [kernel](kernel.md) | 计量与账单口径（Meter） | 可用 | 记录每次模型 / 工具调用的 UsageEvent，按主体与路由聚合出输入、输出 token、调用次数、失败数与耗时，并支持 Quota 上限判定。写入失败只累加 dropped，不拖垮业务链路。 |
| [kernel](kernel.md) | 指标聚合与埋点钩子 | 可用 | 进程内 counter / gauge / timer 聚合器，11 个标准指标名，通过 set_metrics_hook(observer) 把样本交给宿主；未设钩子时热路径只判一次 None，不建字典、不取时钟。 |
| [kernel](kernel.md) | 可观测底座（日志 / trace / 指标钩子） | 可用 | 只用标准库的日志过滤器、TraceContext / Tracer / SpanExporter 协议，以及 11 个标准指标名与 set_metrics_hook 埋点钩子；app_id 与 trace_id 自动注入每条日志。 |
| [kernel](kernel.md) | 细粒度权限（RBAC / ABAC） | 可用 | 角色（capability 集合 + 单链继承）与 ABAC 策略（资源归属 / 租户 / 环境 / 额外 scope）两层判定，结果三态（allow / deny / abstain），默认 fail-closed。 |
| [kernel](kernel.md) | 定时调度器（Cron / Interval / At） | 可用 | 三档时间表达式（间隔带抖动、一次性时间点、标准五字段 Cron）加上 Scheduler / Job / Schedule；任务按名字引用处理器而不是存函数对象，进程重启能把库里的任务装回来，并支持错过时间点的 MisfirePolicy。Cron 另外提供 matches(moment) 直接回答「这一刻是否命中」，与 next_after 同一口径。周字段 0-7，7 与 0 都是周日。 |
| [kernel](kernel.md) | SQLite 持久化适配器（会话 / 任务） | 可用 | 用 SQLite 落地会话、消息与任务的存储实现，按 seq 游标分页拉历史、按 scope 隔离；实现的是 kernel/storage.py 定义的协议，不反过来定义协议。 |
| [kernel](kernel.md) | 策略判定 | 可用 | 用三条内置规则（拒匿名 → 需 scope → 租户归属）判定一次操作，返回放行与否、命中的规则，以及拒绝理由。 |
| [kernel](kernel.md) | 租户分域键 | 可用 | 取当前请求的分域键——isolated 拓扑返回 app_id，shared 拓扑返回主体的 tenant_id。 |
| [knowledge](knowledge.md) | 真语义 embedding（只用标准库） | 可用 | 走 POST {base_url}/embeddings 的嵌入实现。和 HashingEmbedding 一样满足 EmbeddingProvider 协议，但产出的是**真语义**向量——「模型网关」与「model gateway」在它眼里是相关的。 |
| [knowledge](knowledge.md) | 混合检索（向量 + BM25，RRF 融合） | 可用 | 补一条 BM25 关键词召回，与向量路各自排序后用 RRF 只合并**名次**得出最终排序。可选接查询改写器。 |
| [knowledge](knowledge.md) | 文档入库 | 可用 | 把一篇纯文本按选定策略切块、嵌入、写入知识库；同 doc_id 是整体替换而非追加。 |
| [knowledge](knowledge.md) | 知识库文档解析 | 可用 | 把 PDF / Word / HTML / Markdown / 纯文本字节解析成「文本 + 定位信息」的 ParsedDocument，每个块带 locator（页 / 段 / 行 / 标题路径）；四个内置解析器 + DocumentParser 协议，宿主可注册 OCR / 表格等自己的实现。 |
| [knowledge](knowledge.md) | 知识库检索 | 可用 | 先用向量粗召回一批候选，再按选定策略重排，返回带溯源信息的前几条。 |
| [knowledge](knowledge.md) | 知识库概况 | 可用 | 查看文档数、块数、向量数、维度、当前默认策略，以及每篇文档切了多少块。 |
| [mcp](mcp.md) | MCP 握手 | 可用 | 协商 MCP 协议版本，交换 capabilities 与 serverInfo —— 任何 MCP 客户端连上来的第一条消息。 |
| [mcp](mcp.md) | MCP 的 OAuth 2.1 授权（授权码 + PKCE） | 可用 | 远程 MCP server 要求 OAuth 时用的客户端：生成带 PKCE(S256) 的授权 URL、用 code 换 token、过期自动刷新，并把 Bearer 头交给 StreamableHttpTransport 的动态 header_provider。 |
| [mcp](mcp.md) | MCP 调用工具 | 可用 | 按名字调用一个已暴露的工具，返回 content 文本数组与 isError 标志。 |
| [mcp](mcp.md) | MCP 工具清单 | 可用 | 返回当前对外暴露的工具清单，每项含扁平名、描述与 inputSchema。 |
| [mcp](mcp.md) | MCP 客户端（连别人的 MCP server） | 灰度 | 内置 MCP **客户端**：连上一个 MCP server，把它的工具包成 `ToolSpec` 交给 Agent 用。三种传输共用一份协议核心——stdio（起子进程）、Streamable HTTP（一个端点，响应可能是 JSON 也可能是 SSE）、旧版 HTTP+SSE（POST 只投递，结果从另一条长连接回来）。握手、请求按 id 关联、`tools/list` 自动翻页（nextCursor）、工具快照与 `refresh()`、`tools/call` 结果提取、超时与断链都在这一层。Q-27 上收的扩展面（`resources/list`、`resources/read`、`prompts/list`、`prompts/get`、`sampling/createMessage`）挂在同一个 `MCPClient` 上，单列在 `mcp.extensions` 能力里。 |
| [mcp](mcp.md) | MCP 扩展面（resources / prompts / sampling / 分页） | 灰度 | Q-27 上收的 MCP 客户端扩展面。`tools/list` 按 nextCursor 通用翻页（21 个工具每页 10 个能取全且无重复，游标回环直接抛错）、工具结果做快照并支持 refresh() 与 notifications/tools/list_changed 自动失效；新增 list_resources / read_resource / list_prompts / get_prompt，对端 capabilities 未声明时本地先拒、不发请求；sampling/createMessage 作为 server → client 的反向请求由 Sampler 处理。 |
| [memory](memory.md) | 记忆自动抽取 | 可用 | 把对话轮次交给一次结构化模型调用，抽成候选记忆后按 dedupe_key 合并进记忆库；新值覆盖旧值，旧值进 superseded 链；失败只累加 dropped。 |
| [memory](memory.md) | 记忆列表 | 可用 | 列出某个主体下的记忆，最近的在前。可按 kind 与 key 前缀过滤。 |
| [memory](memory.md) | 写入记忆 | 可用 | 往某个主体下写一条记忆。同 scope+kind+key 再次写入是覆盖，version 递增，created_at 保留。 |
| [memory](memory.md) | 记忆召回 | 可用 | 按语义召回某个主体已记住的内容。响应里的 semantic 字段标明是走了向量，还是降级成了子串匹配。 |
| [memory](memory.md) | 记忆 TTL 与跨 scope 检索 | 可用 | 写入时可给存活时长；到期后 get 返回 None、items 与 recall 都不再返回它，但记录仍在库里，要显式调 purge_expired 才真删。recall 支持一次给多个 scope，合并后统一截断。 |
| [model](model.md) | 模型响应缓存 | 可用 | 用 CachingProvider 给任意 ModelProvider 包一层缓存。默认关闭；带工具、高温、多模态的请求永不缓存；流式按原块边界回放，命中时逐块到达的节奏与真实调用一致。 |
| [model](model.md) | 调用方给定候选序列 | 可用 | ainvoke_over / astream_over 收下宿主已经排好的候选序列，按顺序尝试；准入、重试、熔断、降级与结算仍由网关负责。 |
| [model](model.md) | 多模型回退 | 可用 | 用 FallbackProvider 把多个 ModelProvider 串起来，前一个失败按顺序换下一个。哪些错误值得换模型由宿主注入的谓词决定；不传谓词就永不回退。model_id 报主模型的标识，capabilities 取主模型而不是并集。 |
| [model](model.md) | 空闲超时与总超时 | 可用 | 用 IdleTimeoutProvider 给任意 ModelProvider 的流加两道时限——连续多久没有新数据（idle_timeout）与整次调用最多用多久（total_timeout）。两者都用 ModelTimeoutError，但错误文本分别写「连续 Ns 没有新数据」和「总时长 Ns 用尽」。 |
| [model](model.md) | 模型调用（非流式） | 可用 | 经 ModelGateway 发起一次非流式模型调用，返回文本、结束原因与 token 用量。 |
| [model](model.md) | 工具名清洗与 base_url 规范化 | 可用 | 把工具 id 压成模型 API 能接受的函数名（冒号换成下划线、点换成双下划线，非法字符换 _，数字开头补 tool_ 前缀，最后截断到 64 字符）；把误填成完整端点的 base_url 剥回 base。两者都在构造或调用期自动做，不依赖宿主记得写。 |
| [model](model.md) | Agent 走模型网关 | 可用 | 把「某主体 × 某路由」绑成一个 ModelProvider 形状的视图，交给 Agent(model=...)。此后 agent 的每一轮模型调用都走网关的准入（路由 → scope → 配额）与结算（账本 + 计量），调用方拿到的 usage 与账本记的是同一份。 |
| [model](model.md) | 配额状态 | 可用 | 查看当前主体各档配额的已用量、上限、剩余与窗口长度；窗口口径与累计口径并列显示。 |
| [model](model.md) | 单独使用的准入与结算 | 可用 | check_quota(policy, ledger, principal, now=...) 与 record_usage(policy, ledger, principal, usage, now=...) 两个函数，就是 ModelGateway 准入与结算用的那两份判断，可以脱离网关单独调用。 |
| [model](model.md) | 思考内容（reasoning_content） | 可用 | 解析 SSE 里的 reasoning_content（思考 / 思维链），聚合后单独放进 Message.meta['reasoning_content']，不进正文；下一轮请求时由 OpenAI 兼容适配器原样写回 assistant 消息。 |
| [model](model.md) | 供应商私有参数透传 | 可用 | 非保留的 options 原样写进请求体（enable_thinking / thinking_budget / search_options 这类各家私有的开关），保留键（model / messages / stream / stream_options / tools）由适配器保证不被覆盖，值为 None 的项直接不写。 |
| [model](model.md) | 韧性（重试 / 降级 / 熔断） | 可用 | 网关级的三件韧性：按可重试错误退避重试、沿显式链降级、按 provider 模型独立熔断。三件事共用一条调用链，默认全关。 |
| [model](model.md) | 运行时模型配置（接你自己的模型） | 可用 | 在面板上把 `kind` / `base_url` / `model` / `api_key` 下发给 demo_server，之后 `/agent/run` 就走**你的**模型，而不是 demo 的脚本 provider。三个端点——`POST /model/config` 下发、`GET` 读状态、`DELETE` 清除。配置只存进程内存，重启即回到脚本。响应里的 `provider` 是唯一权威：`scripted` 表示没接上，`real:<vendor>:<model>` 才是真接上了。 |
| [model](model.md) | 模型调用（真 SSE） | 可用 | 经 ModelGateway 发起流式调用，并把 Provider 的每一片**即刻**推给客户端（`text/event-stream`）。帧类型三种：`chunk` / `done` / `error`，每帧到达时刻就是时间轴上的时刻。 |
| [model](model.md) | 模型调用（流式） | 可用 | 经 ModelGateway 发起流式调用，逐片拿到增量文本；网关在流结束、调用方中断、provider 抛错三种退出路径上都结算用量。 |
| [model](model.md) | Anthropic Messages 协议适配器 | 灰度 | 内置一份只用标准库的 `ModelProvider` 实现，认的是 **Anthropic Messages 协议**（`POST /v1/messages`、`x-api-key` 头、SSE 命名事件、`tool_use` / `tool_result` content block）。 |
| [model](model.md) | OpenAI 兼容协议适配器 | 灰度 | 内置一份只用标准库的 `ModelProvider` 实现，认的是 **OpenAI 兼容协议**（`POST {base_url}/chat/completions`、SSE 分帧、tool_calls 按 index 分片累积、`stream_options.include_usage`）。DeepSeek / 通义 / 月之暗面 / vLLM / Ollama / one-api 对外都是这套，一份实现覆盖一片。 |
| [modules](modules.md) | 会话与消息 | 可用 | 多轮对话的账本：一条会话（`Conversation`）由若干条消息组成，消息带角色、正文与完整消息体（能原样回灌给模型），按 `seq` 游标分页拉取历史，并与 Agent 串成「追加用户消息 → 跑一轮 → 落库答复」的完整对话。 |
| [modules](modules.md) | 多 Agent 编排（角色协作） | 可用 | 把多个 Agent 装进同一张图，按角色轮流发言；每轮重建上下文，后一位能看到前一位的发言。四种编排（group / planner / supervisor / module）共用同一套检查点、流式与审批底座。 |
| [plugins](plugins.md) | 已装插件 | 可用 | 列出当前 app 上已装配好的插件（包名、模块 id、提供的工具），以及可试装的示例包。 |
| [plugins](plugins.md) | 装插件 | 可用 | 真实装配一个插件包，返回是否成功；失败时给出卡在哪一步、为什么、怎么改。 |
| [sandbox](sandbox.md) | 沙箱能力矩阵 | 可用 | 列出每个沙箱实现**实际**强制了哪些限制，以及没强制的原因。 |
| [sandbox](sandbox.md) | 沙箱出口网关（能出网，但只许出到白名单） | 可用 | 给沙箱容器定一条出口白名单——命中就放行，未命中一律 403。Docker 后端会把容器网络切到 bridge 并注入 HTTP_PROXY/HTTPS_PROXY，容器只能走代理，代理按策略判定后转发。 |
| [sandbox](sandbox.md) | 跨进程实测 | 可用 | 让子进程沙箱真的把 demo.echo 搬到另一个进程里执行，返回结果与耗时。 |
| [session](session.md) | 并发上限实测 | 可用 | 同时借 4 条会话，每条持有 300ms。池的上限是 2，所以结果必然是 2 条成功、2 条等待超时（超时上限 0.2s）。 |
| [session](session.md) | 会话池（复用） | 可用 | 按需借一条会话、用完归还。连借两次拿到的是**同一条**：`created` 不涨、`session_id` 不变。出异常时那条会话被丢弃并关闭，不会回到池里。 |
| [workbench](workbench.md) | 任务列表链路自检 | 可用 | 通过既有 tasksApi.list 拉取当前用户的任务列表，并在面板上展示真实响应与耗时。 |
