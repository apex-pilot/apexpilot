<!-- 本文件由 workbench/scripts/gen-docs.mjs 从 workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# API 参考（总索引）

共 66 项能力，覆盖 19 个模块。按模块查看明细：

- [agentkit](agentkit.md)（6 项）
- [auth](auth.md)（3 项）
- [cli](cli.md)（2 项）
- [connector](connector.md)（2 项）
- [context](context.md)（1 项）
- [event](event.md)（4 项）
- [gateway](gateway.md)（4 项）
- [kernel](kernel.md)（7 项）
- [knowledge](knowledge.md)（3 项）
- [mcp](mcp.md)（4 项）
- [memory](memory.md)（4 项）
- [model](model.md)（8 项）
- [modules](modules.md)（1 项）
- [non-goals](non-goals.md)（3 项）
- [plugins](plugins.md)（2 项）
- [sandbox](sandbox.md)（2 项）
- [session](session.md)（2 项）
- [vertical](vertical.md)（5 项）
- [workbench](workbench.md)（3 项）

## 全部能力

| 模块 | 功能 | 状态 | 一句话 |
|---|---|---|---|
| [agentkit](agentkit.md) | 单 Agent 运行 | 可用 | 给定角色设定、模型与工具集，跑一轮 ReAct 循环：问模型 → 执行工具 → 回填结果 → 再问，直到模型给出不含工具调用的答复，或撞上 `max_steps` 预算。轨迹里每一步都可观察（`model_start` / `tool_call` / `tool_result` / `text_delta` / `step_end` / `final`）。 |
| [agentkit](agentkit.md) | 上下文压缩（失败降级） | 可用 | 历史超过阈值时，把最早的一段对话压成**一条摘要**再发给模型；最近几条保留原文。摘要失败（超时 / 供应商 500 / 返回空）一律降级为截断，调用方永远拿到一个可用的历史。 |
| [agentkit](agentkit.md) | 检索式注入（按 query 捞原话） | 可用 | 从早期历史里按 query 捞出最相关的几条**原话**，拼成一条可插入的消息（带「【相关历史片段】」前缀）。默认用字符 bigram 覆盖率打分，零依赖；要向量相似度就注入自己的 `scorer`。 |
| [agentkit](agentkit.md) | 执行重放（模型响应 tape） | 可用 | 把一次模型调用的完整响应录成 tape（单文件 JSON，按请求内容哈希索引），之后用**同一份请求**放回来，逐 chunk 一致。`record` 打真实模型并落盘，`replay` 的 provider 是 `None`——回放这条路径上没有任何供应商可打，所以 CI 里不需要 API key。 |
| [agentkit](agentkit.md) | 工具调用序列对比（执行重放的 A 层） | 可用 | 同输入跑两遍，比**模型的工具调用序列**——还是不是按原来的顺序调同样的工具、传同样的参数。基准可以从 tape 里直接读（`tool_sequence_from_chunks`），也可以来自上一次真实执行（`tool_sequence` 读 `AgentEvent` 流）。结论给一个布尔，证据给「首个分歧在第几位、哪种形态、参数路径从什么变成了什么」。 |
| [agentkit](agentkit.md) | 工具定义与参数校验 | 可用 | 用 @tool 装饰器把 Python 函数变成工具，自动生成 JSON Schema 并按 Schema 校验模型传来的参数。 |
| [auth](auth.md) | 签发开发令牌 | 可用 | 用 sub / tenant / scopes 换一张 HS256 JWT，签发成功后写入试验台登录态，后续所有面板自动带上。 |
| [auth](auth.md) | 用量汇总 | 可用 | 读 /usage，展示按路由聚合的调用次数、失败数、token 消耗与总耗时。 |
| [auth](auth.md) | 查询当前身份 | 可用 | 带着当前登录态调 /auth/whoami，把服务端认出来的 subject / tenant / scopes 原样显示。 |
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
| [gateway](gateway.md) | 统一响应封装 | 可用 | 纯 ASGI 中间件把业务返回与异常包成 `{"code","message","data","trace_id"}`；`text/event-stream` 与多分片响应原样透传，不改写一个字节。只包 `paths` 显式点名的路径。 |
| [kernel](kernel.md) | 应用工厂与生命周期 | 可用 | create_app(Settings) 构建一个 app 实例，startup/shutdown 管理生命周期；不启动端口、不连库、不读环境变量。 |
| [kernel](kernel.md) | 审计事件契约 | 可用 | AuditEvent + AuditSink 协议 + 十个必发触发点（REQUIRED_ACTIONS）。SDK 只出契约与触发点，落库表、保留期、查询接口全部由宿主实现；写入失败只累加 dropped，不影响业务。 |
| [kernel](kernel.md) | 多实例隔离 | 可用 | 同进程内两个 app 的事件总线、工具注册表、策略、任务队列、模型缓存、模块清单各自独立，互不可见。 |
| [kernel](kernel.md) | 指标聚合与埋点钩子 | 可用 | 进程内 counter / gauge / timer 聚合器，11 个标准指标名，通过 set_metrics_hook(observer) 把样本交给宿主；未设钩子时热路径只判一次 None，不建字典、不取时钟。 |
| [kernel](kernel.md) | 细粒度权限（RBAC / ABAC） | 可用 | 角色（capability 集合 + 单链继承）与 ABAC 策略（资源归属 / 租户 / 环境 / 额外 scope）两层判定，结果三态（allow / deny / abstain），默认 fail-closed。 |
| [kernel](kernel.md) | 策略判定 | 可用 | 用三条内置规则（拒匿名 → 需 scope → 租户归属）判定一次操作，返回放行与否、命中的规则，以及拒绝理由。 |
| [kernel](kernel.md) | 租户分域键 | 可用 | 取当前请求的分域键——isolated 拓扑返回 app_id，shared 拓扑返回主体的 tenant_id。 |
| [knowledge](knowledge.md) | 文档入库 | 可用 | 把一篇纯文本按选定策略切块、嵌入、写入知识库；同 doc_id 是整体替换而非追加。 |
| [knowledge](knowledge.md) | 知识库检索 | 可用 | 先用向量粗召回一批候选，再按选定策略重排，返回带溯源信息的前几条。 |
| [knowledge](knowledge.md) | 知识库概况 | 可用 | 查看文档数、块数、向量数、维度、当前默认策略，以及每篇文档切了多少块。 |
| [mcp](mcp.md) | MCP 握手 | 可用 | 协商 MCP 协议版本，交换 capabilities 与 serverInfo —— 任何 MCP 客户端连上来的第一条消息。 |
| [mcp](mcp.md) | MCP 调用工具 | 可用 | 按名字调用一个已暴露的工具，返回 content 文本数组与 isError 标志。 |
| [mcp](mcp.md) | MCP 工具清单 | 可用 | 返回当前对外暴露的工具清单，每项含扁平名、描述与 inputSchema。 |
| [mcp](mcp.md) | MCP 客户端（连别人的 MCP server） | 灰度 | 内置 MCP **客户端**：连上一个 MCP server，把它的工具包成 `ToolSpec` 交给 Agent 用。三种传输共用一份协议核心——stdio（起子进程）、Streamable HTTP（一个端点，响应可能是 JSON 也可能是 SSE）、旧版 HTTP+SSE（POST 只投递，结果从另一条长连接回来）。握手、请求按 id 关联、`tools/list` 自动翻页、`tools/call` 结果提取、超时与断链都在这一层。 |
| [memory](memory.md) | 记忆自动抽取 | 可用 | 把对话轮次交给一次结构化模型调用，抽成候选记忆后按 dedupe_key 合并进记忆库；新值覆盖旧值，旧值进 superseded 链；失败只累加 dropped。 |
| [memory](memory.md) | 记忆列表 | 可用 | 列出某个主体下的记忆，最近的在前。可按 kind 与 key 前缀过滤。 |
| [memory](memory.md) | 写入记忆 | 可用 | 往某个主体下写一条记忆。同 scope+kind+key 再次写入是覆盖，version 递增，created_at 保留。 |
| [memory](memory.md) | 记忆召回 | 可用 | 按语义召回某个主体已记住的内容。响应里的 semantic 字段标明是走了向量，还是降级成了子串匹配。 |
| [model](model.md) | 模型调用（非流式） | 可用 | 经 ModelGateway 发起一次非流式模型调用，返回文本、结束原因与 token 用量。 |
| [model](model.md) | Agent 走模型网关 | 可用 | 把「某主体 × 某路由」绑成一个 ModelProvider 形状的视图，交给 Agent(model=...)。此后 agent 的每一轮模型调用都走网关的准入（路由 → scope → 配额）与结算（账本 + 计量），调用方拿到的 usage 与账本记的是同一份。 |
| [model](model.md) | 配额状态 | 可用 | 查看当前主体各档配额的已用量、上限、剩余与窗口长度；窗口口径与累计口径并列显示。 |
| [model](model.md) | 韧性（重试 / 降级 / 熔断） | 可用 | 网关级的三件韧性：按可重试错误退避重试、沿显式链降级、按 provider 模型独立熔断。三件事共用一条调用链，默认全关。 |
| [model](model.md) | 模型调用（真 SSE） | 可用 | 经 ModelGateway 发起流式调用，并把 Provider 的每一片**即刻**推给客户端（`text/event-stream`）。帧类型三种：`chunk` / `done` / `error`，每帧到达时刻就是时间轴上的时刻。 |
| [model](model.md) | 模型调用（流式） | 可用 | 经 ModelGateway 发起流式调用，逐片拿到增量文本；网关在流结束、调用方中断、provider 抛错三种退出路径上都结算用量。 |
| [model](model.md) | Anthropic Messages 协议适配器 | 灰度 | 内置一份零依赖的 `ModelProvider` 实现，认的是 **Anthropic Messages 协议**（`POST /v1/messages`、`x-api-key` 头、SSE 命名事件、`tool_use` / `tool_result` content block）。 |
| [model](model.md) | OpenAI 兼容协议适配器 | 灰度 | 内置一份零依赖的 `ModelProvider` 实现，认的是 **OpenAI 兼容协议**（`POST {base_url}/chat/completions`、SSE 分帧、tool_calls 按 index 分片累积、`stream_options.include_usage`）。DeepSeek / 通义 / 月之暗面 / vLLM / Ollama / one-api 对外都是这套，一份实现覆盖一片。 |
| [modules](modules.md) | 会话与消息 | 可用 | 多轮对话的账本：一条会话（`Conversation`）由若干条消息组成，消息带角色、正文与完整消息体（能原样回灌给模型），按 `seq` 游标分页拉取历史，并与 Agent 串成「追加用户消息 → 跑一轮 → 落库答复」的完整对话。 |
| [non-goals](non-goals.md) | 数据导出 / 备份 | 不支持 | 把会话、记忆、知识库、用量导出成文件，或做定期全量备份。 |
| [non-goals](non-goals.md) | 国际化（SDK 侧） | 不支持 | SDK 内建多语言文案、按 locale 切换错误消息与文档。 |
| [non-goals](non-goals.md) | 会议记录 | 不支持 | 录音转写、说话人分离、会议纪要生成与行动项提取。 |
| [plugins](plugins.md) | 已装插件 | 可用 | 列出当前 app 上已装配好的插件（包名、模块 id、提供的工具），以及可试装的示例包。 |
| [plugins](plugins.md) | 装插件 | 可用 | 真实装配一个插件包，返回是否成功；失败时给出卡在哪一步、为什么、怎么改。 |
| [sandbox](sandbox.md) | 沙箱能力矩阵 | 可用 | 列出每个沙箱实现**实际**强制了哪些限制，以及没强制的原因。 |
| [sandbox](sandbox.md) | 跨进程实测 | 可用 | 让子进程沙箱真的把 demo.echo 搬到另一个进程里执行，返回结果与耗时。 |
| [session](session.md) | 并发上限实测 | 可用 | 同时借 4 条会话，每条持有 300ms。池的上限是 2，所以结果必然是 2 条成功、2 条等待超时（超时上限 0.2s）。 |
| [session](session.md) | 会话池（复用） | 可用 | 按需借一条会话、用完归还。连借两次拿到的是**同一条**：`created` 不涨、`session_id` 不变。出异常时那条会话被丢弃并关闭，不会回到池里。 |
| [vertical](vertical.md) | 创作宇宙 | 不支持 | 跨作品的世界观 / 角色 / 素材资产管理，以及它们之间的引用关系。 |
| [vertical](vertical.md) | 数字人 | 不支持 | 形象驱动、语音合成、口型对齐、实时对话数字人。 |
| [vertical](vertical.md) | 长文 / 小说创作 | 不支持 | 分章节大纲、人物设定、章节续写、一致性检查。 |
| [vertical](vertical.md) | Skill（业务级技能包） | 不支持 | 把一段提示词 + 若干工具 + 固定流程打包成「技能」，供用户一键调用。 |
| [vertical](vertical.md) | 视频生成 | 不支持 | 文生视频 / 图生视频 / 视频编辑。 |
| [workbench](workbench.md) | 任务列表链路自检 | 可用 | 通过既有 tasksApi.list 拉取当前用户的任务列表，并在面板上展示真实响应与耗时。 |
| [workbench](workbench.md) | 对话面板自检 | 不支持 | 收发一轮问答，验证 chat 面板的消息渲染、轮次与回填。 |
| [workbench](workbench.md) | 流式面板自检 | 不支持 | 按固定节奏逐条推送 5 个阶段事件，用于验证 stream 面板本身（逐条可见、可中止、耗时统计）。 |
