/**
 * 模型网关接口。打的是 `sdk/examples/demo_server`，走 `/demo` 代理。
 *
 * 这里只放"有哪些端点"；请求怎么发在 demoClient.ts。
 *
 * 一个例外：`streamSse` 不能用 `demoCall`——那个函数会把整个响应体读完再返回
 * JSON，而 SSE 的价值恰好在于「边收边处理」。所以它自己开 `fetch` + reader。
 */
import { DEMO_BASE, demoCall } from './demoClient'
import { ApiError, getToken } from './client'
import { readEventStream, type SseFrame } from './sse'

// 帧类型与分帧逻辑在 sse.ts（事件网关那边共用同一份）：那边多一个 id（续推游标），
// 对这里无影响，但只维护一个结构就不用在两处各修一遍分帧的边界情况
export type { SseFrame }

export interface UsageDict {
  input_tokens: number
  output_tokens: number
  total_tokens: number
}

export interface InvokeResult {
  model: string
  text: string
  finish_reason: string | null
  usage: UsageDict
}

export interface StreamResult {
  model: string
  chunks: string[]
  text: string
  usage: UsageDict
  /** 聚合端点恒为 false；它的语义是「本端点返回聚合体」，不代表宿主做不到流式 */
  streamed: boolean
  /** 真流式端点路径（`/model/stream/sse`） */
  sse_endpoint: string
}

/** `event` 取 demo 定义的 `chunk` / `done` / `error`；结构见 sse.ts。 */

export interface QuotaLimitState {
  name: string
  used: number
  limit: number
  remaining: number
  window_seconds: number | null
  exhausted: boolean
}

export interface QuotaState {
  subject: string
  routes: string[]
  limits: QuotaLimitState[]
}

export interface ResilienceRetryPolicy {
  max_attempts: number
  base_delay: number
  max_delay: number
  jitter: string
  retry_on: string[]
}

export interface ResilienceBreakerPolicy {
  failure_threshold: number
  window_seconds: number
  open_seconds: number
  half_open_max_calls: number
}

export interface ResilienceRoute {
  name: string
  fallbacks: string[]
  retry: ResilienceRetryPolicy | null
  breaker: ResilienceBreakerPolicy | null
}

export interface BreakerSnapshot {
  state: 'closed' | 'open' | 'half_open'
  failures: number
  opened_at: number | null
  probes: number
}

export interface ResilienceState {
  routes: ResilienceRoute[]
  /** 键是 `provider.model_id`：熔断按供应商模型独立，不按路由 */
  breakers: Record<string, BreakerSnapshot>
  flaky: { fails_left: number; calls: number }
  note: string
}

export interface ResilienceTryResult {
  ok: boolean
  requested_route: string
  text?: string
  finish_reason?: string | null
  code?: string
  message?: string
  retry_after?: number | null
  breakers: Record<string, BreakerSnapshot>
  flaky: { fails_left: number; calls: number }
  duration_ms: number
}

export interface GovernedCapabilities {
  supports_tools: boolean
  supports_streaming: boolean
  supports_vision: boolean
}

/**
 * `provider_for` 的结果快照。
 *
 * `model` 与 `vendor_model` 同时给出来是有意为之：前者是调用方看到的路由名，后者是
 * 底层供应商 id。面板上并排显示，才能看出「两者确实是两个东西」，而不是同一个字符串
 * 在两处重复。
 */
export interface GovernedResult {
  subject: string
  model: string
  vendor_model: string
  capabilities: GovernedCapabilities
  text: string | null
  usage: UsageDict
  steps: number
  ledger: { name: string; before: number; after: number; delta: number }[]
}

/**
 * 内置 OpenAI 兼容协议适配器的装配快照。
 *
 * ``configured`` 只表示环境里有没有凭证，**不表示能真调通** —— 所以它与 ``note``
 * 一起展示，避免面板把「装配成功」演绎成「供应商已经通了」。
 */
export interface OpenAiCompatProbe {
  model_id: string
  vendor: string
  model: string
  base_url: string
  capabilities: GovernedCapabilities
  configured: boolean
  note: string
}

/** Anthropic 探针多一个必填字段：max_tokens 在这个协议里不传就是 400。 */
export interface AnthropicProbe extends OpenAiCompatProbe {
  max_tokens: number
}

/**
 * 运行时模型配置的**当前状态**（读回来的时候用）。
 *
 * 注意 `provider` 是唯一权威：`scripted` 表示还在跑 demo 的假供应商，
 * `real:<vendor>:<model>` 才表示真的接上了。别从 `configured` 反推——
 * 那正是「配了没生效」能藏住的地方。
 */
export interface ModelConfigState {
  configured: boolean
  /** `real:<vendor>:<model>` 或 `scripted` */
  provider: string
  kind?: 'openai-compat' | 'anthropic'
  vendor?: string
  model?: string
  base_url?: string
  max_tokens?: number
  timeout?: number
  /** 只回后四位：完整 key 永远不出服务端 */
  key_hint?: string
  note: string
}

/** 下发配置时的入参。`api_key` 只往本地 demo_server 发，不落任何服务端存储。 */
export interface ModelConfigInput {
  kind: 'openai-compat' | 'anthropic'
  vendor: string
  model: string
  base_url: string
  api_key: string
  timeout?: number
  max_tokens?: number
}

export interface ModelConfigSetResult extends ModelConfigState {
  model_id: string
  capabilities: GovernedCapabilities
}

/**
 * 多模型回退的结果快照。
 *
 * `calls` 里会出现同一个 model_id 两次：第一次是「带谓词」的调用，第二次是
 * 「不传谓词」的对照。两段用 `without_predicate` 分开，是因为这组数据的价值
 * 就在对比——同样的候选组合，换个谓词就完全不换模型。
 */
export interface FallbackReport {
  model_id: string
  text: string
  calls: string[]
  switches: { index: number; model_id: string; error: string }[]
  capabilities_from_primary: { supports_tools: boolean; supports_vision: boolean }
  candidates: number
  without_predicate: { raised: string | null; calls: string[] }
  note: string
}

/**
 * 空闲超时与总超时的结果快照。
 *
 * `pieces` 是超时前**已经收到**的分片数：空闲超时下它会很小（对面断了），
 * 总超时下会接近满额（模型就是慢）。数字本身比错误文本更能说明是哪一种。
 */
export interface IdleTimeoutReport {
  idle: { pieces: number; error: string | null }
  total: { pieces: number; error: string | null }
  config_rejected: string | null
  note: string
}

export interface ReasoningReport {
  text: string
  reasoning: string | null
  text_contains_reasoning: boolean
  outbound_assistant_message: Record<string, unknown>
  reasoning_echoed: boolean
  note: string
}

export interface PassthroughReport {
  payload_keys: string[]
  passthrough: Record<string, unknown>
  reserved_untouched: Record<string, unknown>
  none_dropped: boolean
  note: string
}

export interface NormalizationReport {
  tool_names: { id: string; flattened: string; length: number }[]
  base_urls: { input: string; output: string }[]
  provider_base_url: string
  max_name_length: number
  note: string
}

function post<T>(path: string, body: unknown): Promise<T> {
  return demoCall<T>(path, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  })
}

export interface StreamSseOptions {
  /** 每片之间的服务端停顿（毫秒），只服务演示；生产由模型速度决定 */
  delayMs?: number
  /** 中止信号：面板的「停止」按钮靠它真的掐断请求 */
  signal?: AbortSignal
  /** 每收到一帧就回调一次——**这就是「边收边处理」的落点** */
  onFrame?: (frame: SseFrame) => void
}

export const modelApi = {
  /** 非流式调用。路由/scope/配额都在服务端的 ModelGateway 里判。 */
  invoke: (model: string, message: string) => post<InvokeResult>('/model/invoke', { model, message }),

  /** 流式调用（聚合）：服务端逐片产生，但本端点一次返回（见 StreamResult.streamed）。 */
  stream: (model: string, message: string) => post<StreamResult>('/model/stream', { model, message }),

  /**
   * 流式调用（**真 SSE**）：边收边回调，返回全部帧。
   *
   * 为什么不用 `demoCall` / `EventSource`：
   * - `demoCall` 会 `await response.text()` 把体读完再返回，流式就没了；
   * - `EventSource` 只能发 GET、不能带 Authorization 头，而 demo 要 Bearer token。
   * 所以这里用 `fetch` + `ReadableStream` 自己按空行切帧。
   *
   * 分帧（按空行切、处理跨 chunk 的半个汉字）在 `sse.ts`：事件网关那侧共用
   * 同一份实现，不各自维护一套。
   */
  async streamSse(
    model: string,
    message: string,
    options: StreamSseOptions = {},
  ): Promise<SseFrame[]> {
    const headers: Record<string, string> = {
      'content-type': 'application/json',
      accept: 'text/event-stream',
    }
    const token = getToken()
    if (token) headers.authorization = `Bearer ${token}`

    const response = await fetch(`${DEMO_BASE}/model/stream/sse`, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        model,
        message,
        delay_ms: options.delayMs ?? 60,
      }),
      signal: options.signal,
    })

    if (!response.ok) {
      const detail = await response.text()
      throw new ApiError(response.status, `HTTP ${response.status} ${detail}`.trim())
    }
    if (!response.body) {
      throw new Error('响应没有可读流（浏览器过旧或代理把流改写了）')
    }

    const frames = await readEventStream(response.body, {
      onFrame: options.onFrame,
    })
    return frames
  },

  /** 当前主体的各档配额用量。 */
  quota: () => demoCall<QuotaState>('/model/quota'),

  /** 韧性配置 + 熔断器实时状态（`/model/resilience/state`）。 */
  resilience: () => demoCall<ResilienceState>('/model/resilience/state'),

  /** 让 demo 的 flaky 档接下来坏几次（0 = 立刻恢复）。 */
  setFlaky: (fails: number) => post<{ fails_left: number }>('/model/resilience/flaky', { fails }),

  /**
   * 经网关真调一次指定档，看它走了主路由还是降级路由。
   *
   * 返回的 `text` 里带 provider 前缀（`[demo/smart] 收到：...`），所以"这次是谁答的"
   * 不需要额外字段——文本本身就是证据，省掉一处可能与真实路径不一致的元数据。
   */
  tryRoute: (route: string) => post<ResilienceTryResult>('/model/resilience/try', { route }),

  /**
   * 经网关跑一次**真 Agent**（`ModelGateway.provider_for`）。
   *
   * 与 `invoke` 的区别：`invoke` 证明「网关能用」，它证明「**Agent 的模型调用也走网关**」
   * ——所以响应里带的是账本前后差，而不只是文本。缺 scope 时服务端直接 403，
   * 不会被 agent 当成一次工具失败吞掉。
   */
  governed: (model: string, message: string) =>
    post<GovernedResult>('/model/governed', { model, message }),

  /**
   * 内置协议适配器的装配自检（`providers.OpenAICompatibleProvider`）。
   *
   * 服务端不发真实请求：demo 没有凭证，也不该在面板点击时打外网。所以它能证明的
   * 只是「参数合法 + 能立起来 + model_id 归属对不对」，这一点写在 ``note`` 里。
   */
  probeOpenAiCompat: (model: string, baseUrl: string, vendor: string) =>
    post<OpenAiCompatProbe>('/model/openai-compat/probe', {
      model,
      base_url: baseUrl,
      vendor,
    }),

  /**
   * Anthropic Messages 协议适配器的装配自检（`providers.AnthropicProvider`）。
   *
   * 和 OpenAI 兼容探针分两个端点而不是一个「protocol=」参数：两者的必填字段不一样
   * （这里 `max_tokens` 必填、`system` 是顶层字段），合成一个会逼面板传用不上的参数。
   */
  probeAnthropic: (model: string, baseUrl: string, vendor: string, maxTokens: number) =>
    post<AnthropicProbe>('/model/anthropic/probe', {
      model,
      base_url: baseUrl,
      vendor,
      max_tokens: maxTokens,
    }),

  /**
   * 读当前运行时配置。**这是「到底生效了没有」的唯一答案**。
   *
   * 不看 `configured` 反推：进程重启后服务端会回到 `scripted`，而浏览器里
   * 还留着上次填的值——两者不一致时必须以这个返回为准。
   */
  getConfig: () => demoCall<ModelConfigState>('/model/config'),

  /**
   * 下发配置，让 `/agent/run` 走你自己的模型。
   *
   * 服务端会**先装配一次再存**：参数不合法当场 400，不会等点了「跑方案」才炸。
   * 返回体里只有 `key_hint`（后四位），完整 key 不会被回显。
   */
  setConfig: (input: ModelConfigInput) => post<ModelConfigSetResult>('/model/config', input),

  /** 清除配置，回到脚本 provider（demo_server 重启也会回到这里）。 */
  clearConfig: () =>
    demoCall<{ cleared: boolean; provider: string; note: string }>('/model/config', {
      method: 'DELETE',
    }),

  /**
   * 多模型回退：主模型失败换下一个，以及「不传谓词就永不回退」的对照。
   *
   * 只有真实调用序列（`calls`）能证明这件事：只看最终答复，无法区分「备用模型救
   * 回来了」和「主模型本来就通了」。
   */
  fallbackRun: () => post<FallbackReport>('/agent/model-fallback', {}),

  /** 空闲超时与总超时分开的对照：两种都是 ModelTimeoutError，但说的是不同的事。 */
  idleTimeoutRun: () => post<IdleTimeoutReport>('/agent/model-idle-timeout', {}),

  /** 思考内容不进正文、但必须原样回传（否则严格实现的供应商直接 400）。 */
  reasoningRun: () => post<ReasoningReport>('/agent/model-reasoning', {}),

  /** 私有参数原样透传，同时看住保留键不被覆盖、None 不写进请求体。 */
  passthroughRun: () => post<PassthroughReport>('/agent/model-passthrough', {}),

  /** 工具名清洗与 base_url 规范化的逐例对照（含 64 字符上限）。 */
  normalizationRun: () => post<NormalizationReport>('/agent/model-normalization', {}),
}
