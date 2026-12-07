/**
 * API 客户端：错误码提取与认证失败处置。
 *
 * 这三条规则都不是「设计时想到的」，而是面板真实点击暴露出来的（单测全绿、真跑 401）：
 *
 * 1. demo 的错误体是 `{error: {code, message}}`，客户端原来只认 `{detail: {code}}`
 *    与 `{code}` —— 后果是业务码（TAPE_MISS、invalid_token…）在界面上彻底消失，
 *    所有失败都显示成 `HTTP 401`；
 * 2. token 失效后必须**删掉**，否则之后每个面板都带着同一个必然被拒的旧值；
 * 3. 错误文本要写「下一步做什么」，「签名不匹配」看着像框架 bug，实际动作只有一个。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { api, ApiError, getToken, setToken } from '../../api/client'

/** 内存版 localStorage：node 环境没有，且这里只关心「值有没有留下」。 */
function fakeStorage() {
  const store = new Map<string, string>()
  return {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, value: string) => void store.set(key, value),
    removeItem: (key: string) => void store.delete(key),
    clear: () => store.clear(),
    key: (index: number) => Array.from(store.keys())[index] ?? null,
    get length() {
      return store.size
    },
  }
}

/** 只实现 request() 用到的那几个字段。 */
function respondWith(status: number, payload: unknown) {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => ({
      ok: status >= 200 && status < 300,
      status,
      text: async () => JSON.stringify(payload),
    })),
  )
}

beforeEach(() => {
  vi.stubGlobal('localStorage', fakeStorage())
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('api 客户端', () => {
  it('成功响应直接返回解析后的体', async () => {
    respondWith(200, { text: 'ok' })

    await expect(api.post('/agent/run', { text: 'hi' })).resolves.toEqual({ text: 'ok' })
  })

  it('从 {error: {code}} 里取到业务码，而不是退化成 HTTP 状态码', async () => {
    respondWith(400, { error: { code: 'TAPE_MISS', message: 'tape 未命中' } })

    // 业务码优先于后端原文：面板按码分派（TAPE_MISS 有专门的复现说明）
    await expect(api.post('/replay', {})).rejects.toThrow(/TAPE_MISS/)
  })

  it('401 且业务码是 invalid_token：清掉本地令牌，并把下一步写进错误文本', async () => {
    setToken('stale-token')
    respondWith(401, { error: { code: 'invalid_token', message: '签名不匹配' } })

    const failure = await api.post('/agent/run', { text: 'hi' }).catch((error) => error)

    expect(failure).toBeInstanceOf(ApiError)
    expect((failure as ApiError).status).toBe(401)
    // 留着旧值只会让之后每次请求都必然被拒
    expect(getToken()).toBe('')
    // 「签名不匹配」本身不可执行，必须告诉人下一步动作是哪个
    expect((failure as ApiError).message).toMatch(/退出/)
  })

  it('非认证类失败不动本地令牌', async () => {
    setToken('good-token')
    respondWith(400, { error: { code: 'TAPE_MISS', message: 'tape 未命中' } })

    await api.post('/replay', {}).catch(() => undefined)

    expect(getToken()).toBe('good-token')
  })

  it('没有业务码时退回后端原文，再退回 HTTP 状态码', async () => {
    respondWith(500, { error: { message: '内部错误' } })
    await expect(api.get('/x')).rejects.toThrow(/内部错误/)

    respondWith(502, {})
    await expect(api.get('/x')).rejects.toThrow(/HTTP 502/)
  })
})
