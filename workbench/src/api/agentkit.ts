/**
 * agentkit 接口：上下文压缩（`/agent/compress`）、检索式注入（`/agent/recall`）
 * 与执行重放（`/agent/replay` + tape 列表）。
 *
 * 为什么把这三个能力做成可点面板，而不是只写在文档里：它们都是**有代价且会降级**的。
 * 压缩多一次模型调用，失败退成截断；检索会多注入几条历史，失败退成不注入；
 * 回放一旦静默降级去打真实模型，「确定性测试」就变成「偶尔联网、偶尔结果不同」。
 * 三种降级都不报错，只表现为「模型又忘了早期约束」或者「测试怎么忽绿忽红」。
 * 只有真的点一次、看到 `used_model` / `cached` / `injected` / `matches_tape` / `stats`
 * 这些字段，才能分清「生效了」「没触发」「降级了」三种状态。
 */
import { demoCall } from './demoClient'

export interface CompressionReport {
  /** 造了几轮对话（每轮 user + assistant 两条） */
  turns: number
  threshold: number
  keep_recent: number
  /** 压缩前的消息条数 */
  before: number
  /** 压缩后的消息条数（含那 1 条摘要） */
  after: number
  /** 被压成摘要的原始消息条数；降级时为 0 */
  summarized: number
  /** 这次是否真的调了模型 */
  used_model: boolean
  /** 是否命中摘要缓存 */
  cached: boolean
  /** 本次新增的模型调用次数（缓存命中时为 0） */
  model_calls: number
  cache_size: number
  /** 为什么没压 / 为什么降级 */
  note: string
  /** 摘要正文（带「【早期对话摘要】」前缀）；降级时为 null */
  summary: string | null
}

export interface CompressOptions {
  turns?: number
  threshold?: number
  keep_recent?: number
  /** 让摘要供应商失败，用来看「降级到截断」 */
  fail?: boolean
  /** 让摘要供应商变慢（秒），用来看超时降级 */
  delay_s?: number
}

const JSON_HEADERS = { 'content-type': 'application/json' }

export interface RecallHit {
  /** 在原始历史里的下标（排障时回查用） */
  index: number
  role: string
  /** 0..1 的相关度（默认用字符 bigram 覆盖率） */
  score: number
  text: string
}

export interface RecallReport {
  query: string
  turns: number
  top_k: number
  min_score: number
  keep_recent: number
  /** 参与打分的条数（最近窗口之外的） */
  scanned: number
  /** 实际注入的条数 */
  injected: number
  /** 为什么没注入 / 命中了多少 */
  note: string
  /** 拼好的注入消息（带「【相关历史片段】」前缀）；没命中时为 null */
  message: string | null
  hits: RecallHit[]
}

export interface RecallOptions {
  query: string
  turns?: number
  top_k?: number
  min_score?: number
  keep_recent?: number
  max_chars?: number
}

/** 重放的一步。`record` / `play` / `miss` 三态共用这个形状，看 `action` 分辨。 */
export interface ReplayStep {
  action: 'record' | 'play' | 'miss'
  /** 请求内容的 32 位哈希；record 与 play 必须相等（这才能证明是同一个请求） */
  key?: string | null
  text?: string
  /** tape 里这一条包含几个 chunk（不是字符数） */
  chunks?: number
  /** play 专用：回放的文本与 tape 文件里的内容逐字节一致 */
  matches_tape?: boolean
  /** miss 专用：本应报错且真的报错了 */
  rejected?: boolean
  code?: string
  error?: string
  usage?: { input_tokens: number; output_tokens: number }
  /** hits / misses / recorded / partial 四个计数：判别「真的回放了」还是「降级打模型了」 */
  stats: {
    mode: string
    model_id: string
    hits: number
    misses: number
    recorded: number
    partial: number
    tapes: number
  }
  note: string
}

export interface ReplayReport {
  action: string
  model_id: string
  store: { path: string; schema_version: number; tapes: number; size_bytes: number }
  steps: ReplayStep[]
  note: string
}

export interface ReplayTape {
  key: string
  model_id: string
  chunks: number
  text: string
  created_at: string
}

export interface ReplayTapesReport {
  count: number
  /** tape 文件是否真的按 key 排序：决定它在 git 里的 diff 能不能读 */
  sorted_by_key: boolean
  path: string
  schema_version: number
  tapes: ReplayTape[]
}

export interface ReplayOptions {
  message: string
  /** record / play / miss / compare / tapes；默认 compare 一次跑完前三步 */
  action?: string
}

/* ---------------------------------------------------------------- A 层：序列对比 */

/** 一次工具调用的可比形状（不含 id：id 每次都不同，比它必然 100% 不一致）。 */
export interface SequenceStep {
  name: string
  arguments: Record<string, unknown>
}

export interface SequenceArgumentDiff {
  /** 参数路径，如 `arguments.query`、`arguments.items[0].id` */
  path: string
  /** changed / added / removed */
  kind: string
  expected: unknown
  actual: unknown
}

export interface SequenceDivergence {
  index: number
  /** name_changed / arguments_changed / missing / extra */
  kind: string
  expected: SequenceStep | null
  actual: SequenceStep | null
  argument_diffs: SequenceArgumentDiff[]
  /** 参数差异超过上限被截断——不标出来会被误读成「只有这几处不同」 */
  truncated: boolean
}

export interface SequenceReport {
  scenario: string
  match: boolean
  base_len: number
  actual_len: number
  first_divergence: SequenceDivergence | null
  base: SequenceStep[]
  actual: SequenceStep[]
  note: string
}

export interface SequenceOptions {
  /** same / extra / missing / rename / arguments；默认 extra */
  scenario?: string
}

export interface AgentRunEvent {
  /** model_start / text_delta / tool_call / tool_result / step_end / final */
  type: string
  step: number
  text: string
  /** 只有 tool_call / tool_result 事件才有：工具名与参数 */
  tool_name?: string | null
  tool_arguments?: Record<string, unknown> | null
}

export interface AgentRunTool {
  call_id: string | null
  ok: boolean
  value: unknown
  error: string | null
}

export interface AgentRunReport {
  text: string
  steps: number
  usage: { input: number; output: number; total: number }
  tools: AgentRunTool[]
  events: AgentRunEvent[]
  note: string
}

export interface AgentRunOptions {
  text: string
  /** 不传就用服务端的默认预算（4） */
  maxSteps?: number
}

export interface ToolSchemaReport {
  /** @tool 从函数签名生成的 JSON Schema */
  schema: { name: string; description: string; parameters: Record<string, unknown> }
  /** 合法参数通过校验后的规范化结果 */
  accepted: Record<string, unknown>
  /** 非法参数的错误原文；空串表示没被拒（那才是 bug） */
  rejected: string
  rejected_ok: boolean
  note: string
}

export interface ResumeWaiting {
  approval_id: string
  status: string
  request: string
  node_id: string
}

export interface ResumeReport {
  thread_id: string
  target: string
  approval_id: string
  interrupted: { status: string; node: string | null; request: string }
  waiting: ResumeWaiting[]
  approved_by: string
  resumed: { status: string; committed: boolean; committed_by: string | null }
  /** 同一条审批再恢复一次的结果：`rejected` 应该永远是 true */
  resume_again: { rejected: boolean; type: string; error: string }
  /** 证据字段：两次恢复都成功的话这里会是 2 */
  side_effects: { commit_executions: number }
  timeline: { step: string; note: string }[]
}

export interface TraceSpanDto {
  name: string
  span_id: string
  parent_span_id: string | null
  status: string
  duration_ms: number
}

export interface TraceSinkResult {
  run_id: string
  status: string
  path: string[]
  state: Record<string, unknown>
  spans: TraceSpanDto[]
  open_spans: number
  orphan_ends: number
  closed_spans: number
  note: string
}

/** 一次执行里发出来的业务事件。`type` 不在引擎的 9 种生命周期事件里。 */
export interface BusinessEventDto {
  type: string
  payload: Record<string, unknown>
}

export interface EngineEventsReport {
  run_id: string
  /** 引擎自己发的生命周期事件（run_start / node_start / node_end / run_end） */
  engine_events: string[]
  /** 节点里 emit 的业务事件，按发送顺序 */
  business_events: BusinessEventDto[]
  /** 有 sink 那一轮里每次 emit 的返回值（sink 给的 offset） */
  offsets: number[]
  /** 同一张图不给 on_event 再跑一轮时，节点里同样的 emit 的返回值，全是 -1 */
  without_sink_offsets: number[]
  /** 脱离作用域调用 emit 的返回值，恒为 -1 */
  no_sink_offset: number
  /** sink 抛异常那一次：offset 为 -1，且后续节点照常跑完 */
  sink_failure: { offset: number; survived: boolean; error: string }
  /** 执行结束后上下文是否已复位。false 意味着 sink 会泄给下一个请求 */
  after_run_sink_is_none: boolean
  /** 宿主手工 event_scope 包出来的事件类型 */
  manual_scope_types: string[]
  note: string
}

/** 同一个 async 节点函数交给 AsyncEngine 与同步 Engine 的对照结果。 */
export interface EngineAsyncReport {
  graph: { id: string; nodes: number }
  async: {
    status: string
    state: Record<string, unknown>
    elapsed_s: number
    /** 节点里那次 await 的实测秒数 */
    awaited_s: number[]
    engine: string
  }
  sync: {
    status: string
    state: Record<string, unknown>
    engine: string
    /** 唯一能看见信号：coroutine ... was never awaited */
    warnings: string[]
    /** 结果与异步那轮不同——状态是 done 但算错了 */
    silently_wrong: boolean
  }
  note: string
}

/** 运行时上下文：进上下文、不进 state。 */
export interface EngineRuntimeReport {
  graph: { id: string; nodes: number }
  with_runtime: {
    status: string
    state: Record<string, unknown>
    /** 节点真的调了外部依赖的痕迹 */
    db_queries: string[]
  }
  without_runtime: { status: string; state: Record<string, unknown> }
  checkpoint: {
    thread_id: string
    versions: number[]
    state_keys: string[]
    /** 应为空：runtime 不进检查点 */
    runtime_keys_present: string[]
  }
  note: string
}

/** 异步检查点存储：写不写、以及同步 store 的构造期拒绝。 */
export interface EngineCheckpointReport {
  graph: { id: string; nodes: number }
  status: string
  state: Record<string, unknown>
  store: {
    table: string
    interrupts_table: string
    versions: number[]
    latest_version: number
    history_count: number
  }
  node_checkpoints_off: { versions: number[] }
  sync_store_rejected: string | null
  note: string
}

/** 工具分层下发：谁常驻、谁降级、省了多少。 */
export interface ToolTieringReport {
  tools: {
    name: string
    deferred: boolean
    has_full_schema: boolean
    description: string
  }[]
  deferred_names: string[]
  resident_count: number
  deferred_count: number
  payload_chars: { before: number; after: number }
  saved_pct: number
  idempotent: boolean
  activated_description: string
  note: string
}

/** 手写 Schema 工具：两种推导失败的症状与 from_schema 的结果。 */
export interface ToolFromSchemaReport {
  from_function_bare_dict: { raised: string | null }
  from_function_typed_dict: {
    parameters: Record<string, unknown>
    visible_fields: string[]
  }
  from_schema: {
    parameters: Record<string, unknown>
    visible_fields: string[]
  }
  invoke: {
    ok: { ok: boolean; value: unknown }
    bad_args: { ok: boolean; error: string | null }
  }
  proxied: { callable: boolean; name: string; id: string; has_unknown_attr: boolean }
  note: string
}

/** 工具参数凑齐即产出：它在流里的位置就是证据。 */
export interface ToolIncrementalReport {
  /** SSE 事件数（含尾部 usage） */
  events_total: number
  /** 消费方实际收到的 chunk 数 */
  chunks_total: number
  tool_calls: { name: string; arguments: Record<string, unknown> }[]
  text: string
  /** 收到的 chunk 顺序：tool_calls / text / tail */
  timeline: { kind: string; names?: string[]; text?: string }[]
  early: {
    first_call_chunk_index: number | null
    tail_chunk_index: number | null
    /** 工具调用片出现在 tail 之前 = 没等整个流写完 */
    before_stream_end: boolean
  }
  note: string
}

export const agentkitApi = {
  /** 真跑一次 `compress_history`。同样的输入连点两次，第二次会命中缓存。 */
  compress(options: CompressOptions = {}) {
    return demoCall<CompressionReport>('/agent/compress', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify(options),
    })
  },

  /**
   * 真跑一次 `recall_relevant`：把早期历史里与 `query` 相关的原话捞出来。
   *
   * 换个 `query` 再点一次，命中的是**另一条**——这才是「检索」而不是「最近 N 条」。
   */
  recall(options: RecallOptions) {
    return demoCall<RecallReport>('/agent/recall', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify(options),
    })
  },

  /**
   * 真跑一次 tape：record 打真模型并落盘，play **不碰模型**只放回。
   *
   * 最值得点的是 miss：换一条没录过的请求回放，必须报 `TAPE_MISS`。
   * 回放一旦允许静默降级，所谓「确定性测试」就变成偶尔联网、偶尔结果不同。
   */
  replay(options: ReplayOptions) {
    return demoCall<ReplayReport>('/agent/replay', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify(options),
    })
  },

  /** 列出 tape 文件内容：证明「真落盘、按 key 排序、能人工 review」。 */
  tapes() {
    return demoCall<ReplayTapesReport>('/agent/replay/tapes')
  },

  /**
   * 比一次工具调用序列（A 层）：基准与实际都从 chunk 序列里提取。
   *
   * 五种场景对应四种分歧 + 全一致。最值得看的是 extra / missing：
   * 中段插入或删除时，一步探测会把「多调了一个」说出来，而不是误报「换了工具」。
   */
  replaySequence(options: SequenceOptions = {}) {
    return demoCall<SequenceReport>('/agent/replay/sequence', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify(options),
    })
  },

  /**
   * 真跑一次 ReAct 循环：模型发起工具调用 → Agent 执行 → 结果回灌 → 最终答复。
   *
   * 与 `model.invoke` 的差别就在于「有没有第二轮」：这里 `steps` 必然 ≥ 2，
   * 面板能同时看到 tool_call / tool_result / final 三类事件。只有真跑执行链
   * 才有这些，直接回显一句答复是造不出来的。
   */
  /**
   * `@tool` 生成的 Schema，以及它对非法参数的拒绝。
   *
   * 这个能力平时只在出错时才被想起（「模型传了个字符串怎么没拦住」）。把两条路径
   * 并排放，才能同时确认「生成的 Schema 是对的」和「校验真的在跑」——只看到 Schema
   * 本身，说明不了后者。
   */
  toolSchema(text = 'hi', times = 2) {
    return demoCall<ToolSchemaReport>('/agent/tool-schema', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify({ text, times }),
    })
  },

  /**
   * 审批中断全流程：中断 → 落检查点 → 等批 → 恢复 → 再恢复被拒。
   *
   * 面板上要看的不是「能恢复」，而是 `side_effects.commit_executions === 1`
   * 和 `resume_again.rejected === true` —— 这两条才证明「批准只算一次」。
   */
  resume(options: { approver?: string; target?: string } = {}) {
    return demoCall<ResumeReport>('/agent/resume', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify(options),
    })
  },

  run(options: AgentRunOptions) {
    return demoCall<AgentRunReport>('/agent/run', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify({ text: options.text, max_steps: options.maxSteps }),
    })
  },

  /**
   * 真跑一次两节点图，让 `TracingSink` 把引擎事件配成 span 树。
   * `open_spans` 为 0 才是正常收尾；不为 0 说明有事件没发出来。
   */
  traceSink() {
    return demoCall<TraceSinkResult>('/agent/trace-sink', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: '{}',
    })
  },

  /**
   * 真跑一张两节点图，节点里 `emit` 业务事件，宿主 sink 收。
   *
   * 面板上要看四个数字，缺一个这次演示就不完整：`offsets`（sink 真收到了）、
   * `no_sink_offset`（没 sink 时是 -1 而不是报错）、`sink_failure.survived`
   * （观察者故障不毁业务）、`after_run_sink_is_none`（作用域收干净了）。
   */
  engineEvents() {
    return demoCall<EngineEventsReport>('/agent/engine-events', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: '{}',
    })
  },

  /**
   * 同一张图、同一个 `async def` 节点函数跑两遍：AsyncEngine 与同步 Engine。
   *
   * 要看的是 `sync.silently_wrong`：同步引擎不报错，状态照常 `done`，
   * 但下游拿到的是没被 await 的协程对象——只有这条对比能暴露它。
   */
  engineAsync() {
    return demoCall<EngineAsyncReport>('/agent/engine-async', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: '{}',
    })
  },

  /**
   * 运行时上下文：带 runtime 与不带 runtime 各跑一遍同一张图。
   * `checkpoint.runtime_keys_present` 为空才是对的——runtime 不进检查点。
   */
  engineRuntime() {
    return demoCall<EngineRuntimeReport>('/agent/engine-runtime', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: '{}',
    })
  },

  /**
   * 异步检查点存储：开 / 关 node_checkpoints 各跑一遍，再把同步 store 传进去。
   * 最后那一步应该在**构造期**报错，`sync_store_rejected` 就是原文。
   */
  engineCheckpoint() {
    return demoCall<EngineCheckpointReport>('/agent/engine-checkpoint', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: '{}',
    })
  },

  /**
   * 真跑 `apply_tiers`：六个工具、两个常驻。
   *
   * `idempotent` 与 `activated_description` 是两件容易被忽略的事：
   * 分层结果再喂回去不能变形；被激活的工具描述里不能还挂着「需先查参数」。
   */
  toolTiering() {
    return demoCall<ToolTieringReport>('/agent/tool-tiering', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: '{}',
    })
  },

  /**
   * 手写 Schema 的工具：裸 dict / dict[str,Any] / from_schema 三种情形并排。
   * 第一种在构造期就报错，第二种不报错但工具等于白给——这两种失败必须分开看。
   */
  toolFromSchema() {
    return demoCall<ToolFromSchemaReport>('/agent/tool-from-schema', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: '{}',
    })
  },

  /**
   * 真跑 SSE 分片：工具参数一凑齐就产出。
   * `early.before_stream_end` 为真才说明没等整个响应写完。
   */
  toolIncremental() {
    return demoCall<ToolIncrementalReport>('/agent/tool-incremental', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: '{}',
    })
  },
}
