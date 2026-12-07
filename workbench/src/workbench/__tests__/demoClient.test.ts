/**
 * demo 通道：错误文本质量与认证失败处置。
 *
 * 两条用例都来自面板真实点击（单测全绿、页面却显示得像框架 bug）：
 *
 * 1. `demoClient` 原来把 `code + ': ' + message` 拼起来，而后端 message 里本来就带
 *    code，于是面板上出现 `HTTP 401 invalid_token: invalid_token: JWT 应为三段…`；
 * 2. 认证失败时它既不清本地令牌，也不指出下一步 —— `agentkit` / `replay` / `auth`
 *    这些面板全走这条通道，一处没管等于全部没管。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { getToken, setToken } from '../../api/client'
import { demoCall } from '../../api/demoClient'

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

function respondWith(status: number, payload: unknown) {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => ({
      ok: status >= 200 && status < 300,
      status,
      text: async () => JSON.stringify(payload),
      headers: new Headers(),
    })),
  )
}

beforeEach(() => {
  vi.stubGlobal('localStorage', fakeStorage())
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('demo 通道', () => {
  it('401 invalid_token：清掉本地令牌，且业务码只出现一次', async () => {
    setToken('stale-token')
    respondWith(401, {
      error: {
        code: 'invalid_token',
        // 后端 message 自带 code 前缀 —— 这就是被重复拼接的那个
        message: 'invalid_token: JWT 应为三段（header.payload.signature），实际 1 段',
      },
    })

    // demoCall 的返回类型是泛型（这里没指定 = unknown），catch 后是 unknown | Error，
    // 断言成 Error 才能读 message —— 断言本身就是这条用例要验的东西。
    const failure = (await demoCall('/agent/run', { method: 'POST' }).catch((error) => error)) as Error

    expect(getToken()).toBe('')
    expect(failure.message).toMatch(/退出/)
    expect(failure.message.match(/invalid_token/g)).toHaveLength(1)
  })

  it('业务失败：保留状态码，code 与 message 各出现一次', async () => {
    respondWith(400, { error: { code: 'TAPE_MISS', message: 'tape 未命中' } })

    await expect(demoCall('/agent/replay', {})).rejects.toThrow(
      'HTTP 400 TAPE_MISS: tape 未命中',
    )
  })
})
