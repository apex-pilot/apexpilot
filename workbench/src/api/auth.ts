/**
 * 认证接口。
 *
 * 打的是 `sdk/examples/demo_server`，**不是** dashboard 后端 —— 所以走 `/demo`
 * 这条独立代理，而不是 client.ts 的 `/api`。
 *
 * 为什么单独一个文件而不是塞进 client.ts：client 是「请求怎么做」，这里是
 * 「认证有哪些端点」。混在一起的话，将来接真实 IDP 要把 client 也翻一遍。
 */
import { demoCall as call } from './demoClient'

export interface DevTokenRequest {
  sub: string
  tenant?: string
  /** 逗号分隔或数组；空表示没有任何 scope */
  scopes?: string[]
}

export interface DevTokenResponse {
  access_token: string
  token_type: string
}

export interface Identity {
  subject: string
  tenant: string | null
  scopes: string[]
  anonymous: boolean
}

export interface UsageBucket {
  name: string
  calls: number
  failures: number
}

export interface UsageSummary {
  totals: {
    calls: number
    failures: number
    tokens: number
    duration: number
  }
  by_route: UsageBucket[]
  dropped: number
}

export const authApi = {
  /** 健康检查：确认 demo 起来了。不需要凭证。 */
  healthz: () => call<{ ok: boolean; service: string }>('/healthz'),

  /**
   * 签发开发令牌。**仅 demo 有**，真实系统由 IDP 签发。
   * 签发后调用方负责 `setToken()` —— 这个函数不做副作用，便于测试。
   */
  issueDevToken(body: DevTokenRequest) {
    return call<DevTokenResponse>('/auth/dev-token', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(body),
    })
  },

  /** 查当前登录态。token 省略时用本地存的，传空串则强制匿名。 */
  whoami: (token?: string) => call<Identity>('/auth/whoami', {}, token),

  /** 用量汇总。需要有效凭证。 */
  usage: (token?: string) => call<UsageSummary>('/usage', {}, token),

  /** 演示 scope 校验：没有 chat scope 会拿到 403。 */
  echo: (message: string) =>
    call<{ message: string; subject: string }>('/echo', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ message }),
    }),
}
