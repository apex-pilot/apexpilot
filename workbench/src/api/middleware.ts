/**
 * 中间件接口。打的是 `sdk/examples/demo_server`，走 `/demo` 代理。
 *
 * 三个端点各回答一个问题，缺一个都证明不了中间件真的生效：
 *
 * - `/mw/chain`      装了哪几层、实际执行顺序（装配对不对）
 * - `/mw/unified`    响应体是不是 `{code,message,data,trace_id}`（统一响应对不对）
 * - `/mw/idempotent` 同键是否只执行一次（幂等对不对）
 *
 * 都走 `demoCallWithHeaders`：幂等重放的证据在 `x-idempotent-replay` 头里，
 * trace id 头与 body 各一份、可以互相对照。只读 body 是看不出来的。
 */
import { demoCallWithHeaders, type DemoResponse } from './demoClient'

export interface MiddlewareChainView {
  /** 架构声明的 10 层（逻辑序），不随装配变化 */
  declared: string[]
  /** 本宿主实际装配的层，按逻辑序 */
  layers: string[]
  /** 实际执行顺序。unified_response 恒在最前 */
  order: string[]
}

export interface UnifiedEnvelope<T> {
  code: number | string
  message: string
  data: T
  trace_id: string
}

export interface UnifiedPayload {
  endpoint: string
  subject: string
  note: string
}

export interface IdempotentPayload {
  serial: number
  executed: boolean
}

/** 中间件相关的响应统一带这两个头 */
export interface MiddlewareMeta {
  /** 本次是重放而不是真执行 */
  replayed: boolean
  /** 响应头里的 trace id，与 body 中应一致 */
  traceId: string
}

export type MiddlewareResult<T> = DemoResponse<T> & MiddlewareMeta

function annotate<T>(response: DemoResponse<T>): MiddlewareResult<T> {
  return {
    ...response,
    replayed: response.headers.get('x-idempotent-replay') === 'true',
    traceId: response.headers.get('x-trace-id') ?? '',
  }
}

export const middlewareApi = {
  /** 链的实际装配情况。无副作用，可反复点。 */
  chain: async (): Promise<MiddlewareResult<MiddlewareChainView>> =>
    annotate(await demoCallWithHeaders<MiddlewareChainView>('/mw/chain')),

  /** 统一响应：业务返回会被包成 {code,message,data,trace_id}。 */
  unified: async (): Promise<MiddlewareResult<UnifiedEnvelope<UnifiedPayload>>> =>
    annotate(await demoCallWithHeaders<UnifiedEnvelope<UnifiedPayload>>('/mw/unified')),

  /**
   * 幂等：同一个 key 连调两次，第二次应该是重放。
   *
   * 面板不要替调用方记 key —— 键是客户端声明的语义，面板只负责把它原样带上去，
   * 这样才能真的复现「同一个客户端重试」的场景。
   */
  idempotent: async (key: string): Promise<MiddlewareResult<UnifiedEnvelope<IdempotentPayload>>> =>
    annotate(
      await demoCallWithHeaders<UnifiedEnvelope<IdempotentPayload>>('/mw/idempotent', {
        method: 'POST',
        headers: { 'idempotency-key': key },
      }),
    ),
}
