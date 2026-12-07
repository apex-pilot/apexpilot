/**
 * 测试器注册表：错误码提取、未注册 preset 的显式落空、注册项自身的一致性。
 *
 * 最后一条最重要：每个 handler 都必须声明 `apiModule`，否则「接口模块」区块会变成
 * 空话，四件套第④件就断了。
 */
import { describe, it, expect } from 'vitest'
import { TESTER_REGISTRY, extractErrorCode, resolveTester } from '../testers/registry'

describe('extractErrorCode', () => {
  it('从后端消息里取大写下划线错误码', () => {
    expect(extractErrorCode(new Error('TASK_NOT_FOUND: 任务不存在'))).toBe('TASK_NOT_FOUND')
  })

  it('没有业务码时退化为 HTTP 状态码', () => {
    expect(extractErrorCode(new Error('Request failed with status code 404'))).toBe('HTTP_404')
  })

  it('都取不到时返回 undefined，而不是编一个', () => {
    expect(extractErrorCode(new Error('boom'))).toBeUndefined()
  })

  it('接受非 Error 值', () => {
    expect(extractErrorCode('FORBIDDEN')).toBe('FORBIDDEN')
  })
})

describe('resolveTester', () => {
  it('已注册的 preset 能取到 handler', () => {
    expect(resolveTester('tasks.list')).toBeTruthy()
  })

  it('未注册的 preset 返回 null（界面据此显示明确提示，而不是空白）', () => {
    expect(resolveTester('none')).toBeNull()
    expect(resolveTester('does.not.exist')).toBeNull()
  })
})

describe('注册表自身一致性', () => {
  it('每个 handler 都声明了 apiModule 与 hitsBackend', () => {
    for (const [preset, handler] of Object.entries(TESTER_REGISTRY)) {
      expect(handler.label, preset).toBeTruthy()
      expect(handler.apiModule, preset).toBeTruthy()
      expect(typeof handler.hitsBackend, preset).toBe('boolean')
      expect(typeof handler.run, preset).toBe('function')
    }
  })

  it('至少有一个真正打后端的 handler（否则试验台只是玩具）', () => {
    expect(Object.values(TESTER_REGISTRY).some((h) => h.hitsBackend)).toBe(true)
  })

  it('自检类 handler 必须显式标 hitsBackend=false，不能冒充真实调用', () => {
    for (const [preset, handler] of Object.entries(TESTER_REGISTRY)) {
      if (preset.endsWith('selfcheck')) {
        expect(handler.hitsBackend, preset).toBe(false)
      }
    }
  })
})
