/**
 * demo_server 的请求通道。auth / model / middleware 等 api 模块共用。
 *
 * 为什么单独一个文件：它服务的后端是 `sdk/examples/demo_server`，**不是**
 * dashboard 后端（那个走 client.ts 的 `/api`）。把"打哪个后端"和"请求怎么发"
 * 分开，将来换真实网关时只改这里的 base，不动调用方。
 */
import { ApiError, clearToken, getToken } from './client'
import { authFailureHint, formatHttpError, isAuthFailure, parseErrorPayload } from './errors'

const DEMO_BASE = (import.meta.env.VITE_APEX_DEMO_BASE || '/demo').replace(/\/+$/, '')

export { DEMO_BASE }

export interface DemoResponse<T> {
  data: T
  headers: Headers
}

async function demoFetch<T>(
  path: string,
  init: RequestInit = {},
  token?: string,
): Promise<DemoResponse<T>> {
  const headers = new Headers(init.headers)
  headers.set('accept', 'application/json')
  const bearer = token ?? getToken()
  if (bearer) headers.set('authorization', `Bearer ${bearer}`)

  let response: Response
  try {
    response = await fetch(`${DEMO_BASE}${path}`, { ...init, headers })
  } catch (cause) {
    // 网络层直接抛 TypeError（后端没起、代理没配）。不包一层的话界面上只有
    // "Failed to fetch"，看不出到底是没启动还是路径写错。
    throw new Error(
      `连不上 demo_server（${DEMO_BASE}${path}）：${(cause as Error).message}。` +
        '确认已运行 `cd sdk && python -m demo_server`',
    )
  }

  let payload: unknown = null
  const text = await response.text()
  if (text) {
    try {
      payload = JSON.parse(text)
    } catch {
      // 非 JSON 响应（代理错误页之类）就把原文交给下面，别吞掉
      payload = text
    }
  }

  if (!response.ok) {
    const parsed = parseErrorPayload(payload)

    if (isAuthFailure(response.status, parsed.code)) {
      // 与 client.ts 同一条规则：失效的 token 必须清掉，并告诉人下一步去点哪里。
      // （这段曾经只在 /api 通道里有，demo 通道于是继续打印双重业务码。）
      clearToken()
      throw new ApiError(
        response.status,
        formatHttpError(response.status, { code: parsed.code, message: authFailureHint() }),
      )
    }

    throw new ApiError(response.status, formatHttpError(response.status, parsed))
  }
  return { data: payload as T, headers: response.headers }
}

export async function demoCall<T>(
  path: string,
  init: RequestInit = {},
  token?: string,
): Promise<T> {
  return (await demoFetch<T>(path, init, token)).data
}

/**
 * 连响应头一起返回。
 *
 * 只读 body 是看不出「这次是重放还是真执行」的——那个信息在
 * `x-idempotent-replay` 头里；trace id 也一样，body 与头各一份。
 * 面板要证明中间件真的生效，必须能拿到头。
 */
export async function demoCallWithHeaders<T>(
  path: string,
  init: RequestInit = {},
  token?: string,
): Promise<DemoResponse<T>> {
  return demoFetch<T>(path, init, token)
}
