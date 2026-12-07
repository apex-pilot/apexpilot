/**
 * 三项纯库能力的 demo 接口：结构化输出 / 响应缓存 / 文档解析。
 *
 * 它们没有独立的业务域 api 文件——都打 `sdk/examples/demo_server`，
 * 且各自只暴露一个端点。放在一个文件里，避免为三个一行的 api 各建一个模块。
 */
import { demoCall } from './demoClient'

function post<T>(path: string, body: unknown): Promise<T> {
  return demoCall<T>(path, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  })
}

export interface StructuredResult {
  ok: boolean
  value?: Record<string, unknown>
  via?: string
  repairs?: number
  calls: number
  error_code?: string
  errors?: string[]
  text?: string
}

export interface CacheResult {
  enabled: boolean
  same_text: boolean
  text: string
  hits: number
  misses: number
  skip_reasons: Record<string, number>
}

export interface ParsedBlock {
  text: string
  locator: Record<string, unknown>
}

export interface ParseResult {
  ok: boolean
  parser?: string
  blocks?: ParsedBlock[]
  extensions?: string[]
  error_code?: string
  message?: string
}

export const libraryApi = {
  structured: (bad: boolean) => post<StructuredResult>('/agent/structured', { bad }),
  cache: (enabled: boolean) => post<CacheResult>('/model/cache', { enabled }),
  parse: (filename: string) => post<ParseResult>('/knowledge/parse', { filename }),
}
