/**
 * manifest 协议：必填校验、状态映射、完成度聚合、能力清单导出。
 *
 * 这些断言守的是「一份写错的 yaml 应该当场被拦住，而不是让页面显示半截内容」。
 */
import { describe, it, expect } from 'vitest'
import {
  MANIFEST_STATUSES,
  MANIFEST_TO_FEATURE_STATUS,
  ManifestError,
  summarize,
  toCapabilityList,
  validateManifest,
  type FeatureManifest,
} from '../types'

function validRaw(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    feature: 'module.demo',
    title: '演示功能',
    module: 'demo',
    status: 'stable',
    description: { what: '是什么', why: '为什么', notDoing: '不做什么' },
    usage: { sdk: 'print(1)', http: 'curl x' },
    inputs: [{ name: 'a', type: 'string', required: true }],
    outputs: [{ name: 'b', type: 'string' }],
    errors: [{ code: 'E1', message: '出错了', trigger: '传空值' }],
    tester: { type: 'form', preset: 'demo.preset' },
    related: [],
    ...overrides,
  }
}

describe('validateManifest', () => {
  it('接受一份完整 manifest 并带上来源', () => {
    const manifest = validateManifest(validRaw(), 'features/demo/a.yaml')
    expect(manifest.feature).toBe('module.demo')
    expect(manifest.source).toBe('features/demo/a.yaml')
    expect(manifest.status).toBe('stable')
  })

  it('缺必填段时一次列出全部问题', () => {
    const raw = validRaw()
    delete raw.usage
    delete raw.related
    let caught: ManifestError | null = null
    try {
      validateManifest(raw, 'features/demo/a.yaml')
    } catch (error) {
      caught = error as ManifestError
    }
    expect(caught).toBeInstanceOf(ManifestError)
    // 挤牙膏式报错会让人改一条跑一次，这里必须一次给全
    expect(caught!.problems).toEqual(
      expect.arrayContaining([expect.stringContaining('缺少必填段 usage'), expect.stringContaining('缺少必填段 related')]),
    )
  })

  it('拒绝未知 status', () => {
    expect(() => validateManifest(validRaw({ status: 'done' }), 'x.yaml')).toThrow(/status 必须是/)
  })

  it('拒绝未知 tester.type', () => {
    expect(() =>
      validateManifest(validRaw({ tester: { type: 'graph', preset: 'p' } }), 'x.yaml'),
    ).toThrow(/tester\.type 必须是/)
  })

  it('errors 不允许为空：至少要有一个可复现的异常输入', () => {
    expect(() => validateManifest(validRaw({ errors: [] }), 'x.yaml')).toThrow(/errors 至少要有 1 项/)
  })

  it('description 缺 notDoing 时报错', () => {
    expect(() =>
      validateManifest(validRaw({ description: { what: 'a', why: 'b' } }), 'x.yaml'),
    ).toThrow(/description 缺少 notDoing/)
  })

  it('inputs 缺 name / type 时报错', () => {
    expect(() => validateManifest(validRaw({ inputs: [{ type: 'string' }] }), 'x.yaml')).toThrow(
      /inputs\[0\] 缺少 name/,
    )
  })

  it('errors 缺 trigger 时报错（说明怎么复现才能修）', () => {
    expect(() =>
      validateManifest(validRaw({ errors: [{ code: 'E', message: 'm' }] }), 'x.yaml'),
    ).toThrow(/errors\[0\] 缺少 trigger/)
  })

  it('根节点不是对象时报错', () => {
    expect(() => validateManifest('oops', 'x.yaml')).toThrow(/根节点必须是对象/)
  })
})

describe('状态映射', () => {
  it('四种 manifest 状态都有对应的 UI 徽标状态', () => {
    for (const status of MANIFEST_STATUSES) {
      expect(MANIFEST_TO_FEATURE_STATUS[status]).toBeTruthy()
    }
  })

  it('wip 与 planned 映射到不同徽标（开发中 ≠ 未开工）', () => {
    expect(MANIFEST_TO_FEATURE_STATUS.wip).not.toBe(MANIFEST_TO_FEATURE_STATUS.planned)
  })
})

describe('summarize', () => {
  const manifests: FeatureManifest[] = [
    validateManifest(validRaw({ feature: 'a.one', module: 'a', status: 'stable' }), 'a1.yaml'),
    validateManifest(validRaw({ feature: 'a.two', module: 'a', status: 'planned' }), 'a2.yaml'),
    validateManifest(validRaw({ feature: 'b.one', module: 'b', status: 'wip' }), 'b1.yaml'),
    validateManifest(validRaw({ feature: 'b.two', module: 'b', status: 'stable' }), 'b2.yaml'),
  ]

  it('统计各状态与各模块', () => {
    const summary = summarize(manifests)
    expect(summary.total).toBe(4)
    expect(summary.byStatus).toEqual({ stable: 2, beta: 0, wip: 1, planned: 1 })
    expect(summary.modules.map((m) => m.module)).toEqual(['a', 'b'])
    expect(summary.modules[0]).toMatchObject({ total: 2, stable: 1, planned: 1 })
  })

  it('可用率 = stable / total', () => {
    expect(summarize(manifests).completion).toBe(0.5)
  })

  it('空集合时可用率为 0 而不是 NaN', () => {
    expect(summarize([]).completion).toBe(0)
  })
})

describe('toCapabilityList', () => {
  const manifests = [
    validateManifest(validRaw({ feature: 'z.last', module: 'z' }), 'z.yaml'),
    validateManifest(validRaw({ feature: 'a.first', module: 'a' }), 'a.yaml'),
  ]

  it('按能力 id 排序，便于 diff', () => {
    const list = toCapabilityList(manifests, new Date('2026-01-01T00:00:00Z'))
    expect(list.capabilities.map((c) => c.id)).toEqual(['a.first', 'z.last'])
    expect(list.generated_at).toBe('2026-01-01T00:00:00.000Z')
  })

  it('限制说明里同时给出「不做什么」和错误码', () => {
    const list = toCapabilityList(manifests)
    const first = list.capabilities[0]
    expect(first.limitations[0]).toContain('不做：')
    expect(first.limitations.join('\n')).toContain('E1')
  })

  it('输入以 name: type 形式导出', () => {
    expect(toCapabilityList(manifests).capabilities[0].inputs).toEqual(['a: string'])
  })
})
