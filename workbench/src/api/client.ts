/**
 * 极简 API 客户端：只做试验台需要的三件事 —— 拼地址、带 token、把错误写成可识别的文本。
 *
 * 地址一律相对路径（`/api`），dev 走 vite proxy、生产走同源反代。
 * 需要连另一台后端时写 `VITE_API_BASE=http://host:port`。
 *
 * 关于登录态：localStorage 按 origin 隔离，试验台跑在 5174、宿主跑在 5555 时
 * **拿不到宿主的 token**。所以打开页面时可以从地址栏收一次性 token：
 *
 *     http://localhost:5174/?token=<access_token>
 *
 * 收下后写进 localStorage 并把参数从地址栏抹掉，后续请求自动带上。
 */

import { authFailureHint, formatHttpError, isAuthFailure, parseErrorPayload } from './errors'

const RAW_BASE = (import.meta.env.VITE_API_BASE || '').replace(/\/+$/, '')

export const API_BASE = `${RAW_BASE}/api`

const TOKEN_KEY = 'ai_cli_auth'

/**
 * 从 `?token=` 收一次性 token 并清除地址栏参数。
 *
 * 存在的理由：手工调试时去 devtools 里拼 JSON 太麻烦，而把 token 留在 URL 里
 * 又会被复制分享出去。收下即抹掉是这两者的折中。
 */
export function absorbTokenFromUrl(): void {
  const url = new URL(window.location.href)
  const token = url.searchParams.get('token')
  if (!token) return
  try {
    localStorage.setItem(TOKEN_KEY, JSON.stringify({ access_token: token }))
  } catch {
    // 隐私模式下写不进去，就本次会话内也不带 token，不阻断页面
  }
  url.searchParams.delete('token')
  window.history.replaceState(null, '', url)
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message)
    this.name = 'ApiError'
  }
}

/**
 * 写入登录态。auth 面板签发到 token 后调它，后续所有请求自动带上。
 * 单独导出而不是让面板自己写 localStorage —— KEY 只应有一处定义。
 */
export function setToken(accessToken: string): void {
  try {
    localStorage.setItem(TOKEN_KEY, JSON.stringify({ access_token: accessToken }))
  } catch {
    // 隐私模式写不进去：本次会话内退化为「未登录」，不阻断流程
  }
}

/**
 * 清掉登录态。**失效的 token 必须删**，不能留着：它不会自己变好，只会让之后每一次
 * 请求都带着一个必然被拒的旧值。
 *
 * 这条规则来自面板真实点击暴露的问题：demo 每次重启都重新生成签名密钥，浏览器里的
 * 旧 token 于是变成「签名不匹配」，而页面既不清理也不说该做什么，看着像框架坏了。
 */
export function clearToken(): void {
  try {
    localStorage.removeItem(TOKEN_KEY)
  } catch {
    // 隐私模式本来也可能写不进去，忽略
  }
}

export function getToken(): string {
  try {
    const raw = localStorage.getItem(TOKEN_KEY)
    if (raw) return JSON.parse(raw).access_token || ''
  } catch {
    // 存储里是脏数据就当没登录，不阻断页面
  }
  return ''
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = {}
  const token = getToken()
  if (token) headers.Authorization = `Bearer ${token}`
  if (body !== undefined) headers['Content-Type'] = 'application/json'

  const response = await fetch(API_BASE + path, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  })

  const text = await response.text()
  let payload: unknown = null
  if (text) {
    try {
      payload = JSON.parse(text)
    } catch {
      payload = text
    }
  }

  if (!response.ok) {
    const parsed = parseErrorPayload(payload)

    if (isAuthFailure(response.status, parsed.code)) {
      // 清掉旧值并把「下一步做什么」写进错误文本：只说「签名不匹配」会让人以为是
      // 框架的 bug，而实际动作只有一个 —— 退出后回登录页重新签发。
      clearToken()
      throw new ApiError(
        response.status,
        formatHttpError(response.status, { code: parsed.code, message: authFailureHint() }),
      )
    }

    throw new ApiError(response.status, formatHttpError(response.status, parsed))
  }

  return payload as T
}

export const api = {
  get: <T>(path: string) => request<T>('GET', path),
  post: <T>(path: string, body?: unknown) => request<T>('POST', path, body),
  del: <T>(path: string) => request<T>('DELETE', path),
}
