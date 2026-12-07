/**
 * 事件网关接口。打的是 `sdk/examples/demo_server`，走 `/demo` 代理。
 *
 * 三个端点，对应网关的三件事：
 *
 * - `subscribe`：真 SSE 订阅。服务端把事件**边发生边推**，客户端不必轮询；
 * - `publish`：发一条事件（面板用它造数——不然订阅那头永远没东西可看）；
 * - `stats`：订阅者数与投递/丢弃/断开计数。
 *
 * 为什么不用浏览器的 `EventSource`：它只能发 GET 且**不能带 Authorization 头**，
 * 而 demo 要 Bearer token；它还会自己决定 `Last-Event-ID`，而我们要让调用方
 * 显式控制续推游标（面板上要能演示「从第 N 条之后接着读」）。所以用 fetch + 手工分帧。
 */
import { ApiError, getToken } from './client'
import { DEMO_BASE, demoCall } from './demoClient'
import { readEventStream, type SseFrame } from './sse'

export interface EventGatewayStats {
  subscribers: number
  /** 推给订阅者的条数（同一事件给 3 个订阅者就是 3） */
  delivered: number
  /** 观测类背压丢掉的条数 */
  dropped: number
  /** 领域类背压断开的订阅者数 */
  overflowed: number
  /** 被白名单拒掉的订阅请求数 */
  rejected: number
  /** offset（能续推）/ none（没配存储，只能收新事件） */
  replay: string
  allowed_topics: string[]
}

export interface PublishResult {
  type: string
  event_id: string
  /** 全局递增的事件序号；没配存储时为 0 */
  offset: number
  replay: string
}

export interface PublishOptions {
  topic: string
  payload?: Record<string, unknown>
}

export interface SubscribeOptions {
  /** 订阅哪些主题前缀，如 `['domain.order']` */
  topics: string[]
  /** 从哪个 offset 之后开始读；不传则从头（有存储时会把历史补给你） */
  lastEventId?: number | null
  /** 面板上不能真的永远订阅下去：到点自动掐断（默认 3 秒） */
  durationMs?: number
  signal?: AbortSignal
  onFrame?: (frame: SseFrame) => void
}

export const eventsApi = {
  /** 网关统计。无副作用，可反复点。 */
  stats: () => demoCall<EventGatewayStats>('/events/stats'),

  /** 发一条事件。topic 必须在网关白名单内，否则 400。 */
  publish(options: PublishOptions) {
    return demoCall<PublishResult>('/events/publish', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(options),
    })
  },

  /**
   * 订阅事件（真 SSE）。到 `durationMs` 或外部 abort 时结束，返回**已收到的帧**。
   *
   * `last-event-id` 由这里显式发头：浏览器不会替你发（那是 EventSource 的私有行为）。
   * 带它就能从断点续读，这正是「至少一次」在客户端的落点。
   */
  async subscribe(options: SubscribeOptions): Promise<SseFrame[]> {
    const query = new URLSearchParams({ topics: options.topics.join(',') })
    const headers: Record<string, string> = { accept: 'text/event-stream' }
    const token = getToken()
    if (token) headers.authorization = `Bearer ${token}`
    if (options.lastEventId != null) headers['last-event-id'] = String(options.lastEventId)

    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), options.durationMs ?? 3000)
    options.signal?.addEventListener('abort', () => controller.abort(), { once: true })

    try {
      const response = await fetch(`${DEMO_BASE}/events?${query}`, {
        headers,
        signal: controller.signal,
      })
      if (!response.ok) {
        const detail = await response.text()
        throw new ApiError(response.status, `HTTP ${response.status} ${detail}`.trim())
      }
      if (!response.body) {
        throw new Error('响应没有可读流（浏览器过旧或代理把流改写了）')
      }
      return await readEventStream(response.body, { onFrame: options.onFrame })
    } finally {
      clearTimeout(timer)
      // 服务端那条流不会自己结束，掐断是正常收工
      controller.abort()
    }
  },
}
