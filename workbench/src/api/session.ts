/**
 * 会话池接口。打的是 `sdk/examples/demo_server`，走 `/demo` 代理。
 *
 * 三个端点对应池的三件行为，缺一个都演示不完整：
 *
 * - `stats`：**当前状态**（空闲几条、在用几条、上限多少）；
 * - `borrow`：**复用**（连点两次，`created` 不涨、`session_id` 不变）；
 * - `burst`：**上限**（并发借 4 条，2 条成功 2 条超时）。
 *
 * 只做 `borrow` 不做 `burst` 的话，面板上永远看不到「上限真的挡住了」——
 * 串行点击不可能触发上限，那这个池最有价值的那条约束就等于没被验证。
 */
import { demoCall } from './demoClient'

export interface SessionPoolStats {
  /** 空闲（已归还、可复用）的会话数 */
  idle: number
  /** 正在被持有的会话数 */
  in_use: number
  /** 池的上限（demo 里固定 2） */
  max_size: number
  closed: boolean
  /** 累计创建过多少条 —— 复用生效时它不会涨 */
  created: number
  /** 累计借出次数 */
  borrowed: number
}

export interface SessionBorrow {
  session_id: number
  /** 这条会话被借过几次；>1 就是复用 */
  hits: number
  reused: boolean
  created: number
  idle: number
  in_use: number
  duration_ms: number
}

export interface SessionBurstItem {
  ok: boolean
  /** 失败原因（池满等待超时）。成功项没有这个字段 */
  error?: string
  session_id?: number
  hits?: number
  reused?: boolean
  created?: number
  duration_ms?: number
}

export interface SessionBurst {
  n: number
  hold_ms: number
  /** 借成功的条数 */
  ok: number
  /** 撞上限、等待超时的条数 */
  timeout: number
  results: SessionBurstItem[]
  idle: number
  in_use: number
  max_size: number
  closed: boolean
}

const JSON_HEADERS = { 'content-type': 'application/json' }

export const sessionApi = {
  /** 池的实时快照。无副作用，可反复点。 */
  stats: () => demoCall<SessionPoolStats>('/session/stats'),

  /** 借一条会话，持有 `holdMs` 后自动归还。 */
  borrow(holdMs = 0) {
    return demoCall<SessionBorrow>('/session/borrow', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify({ hold_ms: holdMs }),
    })
  },

  /** 并发借 `n` 条（每个持有 `holdMs` 毫秒），用来看上限是否生效。 */
  burst(n = 4, holdMs = 300) {
    return demoCall<SessionBurst>('/session/burst', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify({ n, hold_ms: holdMs }),
    })
  },
}
