/**
 * 连接器接口。打的是 `sdk/examples/demo_server`，走 `/demo` 代理。
 *
 * 四个端点，对应连接器的四件事：
 *
 * - `inbound`：收一条外部消息。同一个 `external_id` 再投一次 → `duplicate: true`；
 * - `send`：按通道投递。`fail: true` 把内置通道切到必失败，连投几次即可打开熔断；
 * - `reset`：复位熔断（换好密钥后不必等满 `open_seconds`）；
 * - `stats`：每通道的 sent / failed / rejected / circuit + 入站计数。
 *
 * 为什么 `send` 返回 `attempts` 而不只是 `ok`：熔断打开时 `attempts === 0`，
 * 说明**请求根本没发出去**。把它和「发出去了但对方 500」混成一个 `ok: false`，
 * 调用方就没法区分「我该重试」和「我该等」。
 */
import { demoCall } from './demoClient'

export interface ConnectorChannelStats {
  name: string
  sent: number
  failed: number
  /** 撞熔断被拒的次数（请求没发出去） */
  rejected: number
  /** closed / open / half_open */
  circuit: string
  /** 连续失败计数（成功一次即清零） */
  failures: number
}

export interface ConnectorStats {
  channels: ConnectorChannelStats[]
  inbound: { accepted: number; duplicate: number }
  /** 去重表里现存多少键；自定义 DedupeStore 时为 null */
  dedupe_size: number | null
}

export interface InboundResult {
  accepted: boolean
  duplicate: boolean
  /** 去重键：`channel:external_id` */
  key: string
  /** 重复时给出首次时间（epoch 秒） */
  first_seen_at: number | null
  stats: ConnectorStats
}

export interface SendResult {
  ok: boolean
  channel: string
  external_id: string | null
  /** 0 表示熔断挡住了，请求没发出去 */
  attempts: number
  /** circuit_open / credential / channel_error；成功时为 null */
  error_code: string | null
  /** 原始异常文本 */
  error: string | null
  circuit: string
  stats: ConnectorChannelStats
}

export interface InboundOptions {
  channel?: string
  external_id: string
  sender?: string
  text?: string
  thread_id?: string
}

export interface SendOptions {
  channel?: string
  text: string
  reply_to?: string
  /** 让内置通道抛错，用来演示熔断 */
  fail?: boolean
}

const JSON_HEADERS = { 'content-type': 'application/json' }

export const connectorApi = {
  /** 投一条入站消息。重复投递是**正常结果**（duplicate），不是错误。 */
  inbound(options: InboundOptions) {
    return demoCall<InboundResult>('/connector/inbound', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify(options),
    })
  },

  /** 按通道投递一条出站消息。 */
  send(options: SendOptions) {
    return demoCall<SendResult>('/connector/send', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify(options),
    })
  },

  /** 复位熔断（不传通道则全部）。 */
  reset(channel?: string) {
    return demoCall<{ ok: boolean; stats: ConnectorStats }>('/connector/reset', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify(channel ? { channel } : {}),
    })
  },

  /** 全量统计。无副作用，可反复点。 */
  stats: () => demoCall<ConnectorStats>('/connector/stats'),
}
