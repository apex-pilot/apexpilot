/**
 * manifest 加载：好文件照常解析、坏文件只进告警、重复 id 能被发现。
 *
 * 关键断言是「坏一份不影响其余」——试验台是给人日常用的，不能因为别人写错一个 yaml
 * 就整页白屏。
 */
import { describe, it, expect } from 'vitest'
import { loadFeatures, shortenSource } from '../loader'

const GOOD = `
feature: demo.good
title: 好的
module: demo
status: stable
description:
  what: 是什么
  why: 为什么
  notDoing: 不做什么
usage:
  sdk: print(1)
  http: curl x
inputs: []
outputs: []
errors:
  - code: E1
    message: 出错了
    trigger: 传空值
tester:
  type: form
  preset: demo.preset
related: []
`

describe('loadFeatures', () => {
  it('解析合法 yaml', () => {
    const { features, errors } = loadFeatures({ '/app/features/demo/good.yaml': GOOD })
    expect(errors).toEqual([])
    expect(features).toHaveLength(1)
    expect(features[0].feature).toBe('demo.good')
  })

  it('单个坏文件只进告警，不拖垮其余', () => {
    const { features, errors } = loadFeatures({
      '/app/features/demo/good.yaml': GOOD,
      '/app/features/demo/bad.yaml': 'feature: only-this\n',
    })
    expect(features).toHaveLength(1)
    expect(errors).toHaveLength(1)
    expect(errors[0].source).toBe('features/demo/bad.yaml')
    expect(errors[0].problems.length).toBeGreaterThan(0)
  })

  it('yaml 语法错误也收敛成告警而不是抛出', () => {
    const { features, errors } = loadFeatures({ '/app/features/x.yaml': 'feature: [unclosed' })
    expect(features).toEqual([])
    expect(errors).toHaveLength(1)
  })

  it('重复 feature id 被报出来（否则两份 manifest 会互相覆盖）', () => {
    const { errors } = loadFeatures({
      '/app/features/a.yaml': GOOD,
      '/app/features/b.yaml': GOOD.replace('demo.good', 'demo.good'),
    })
    expect(errors.some((e) => e.problems.join().includes('重复'))).toBe(true)
  })

  it('空集合不报错', () => {
    expect(loadFeatures({})).toEqual({ features: [], errors: [] })
  })
})

describe('shortenSource', () => {
  it('把绝对路径裁成 features/ 开头，报错时可读', () => {
    expect(shortenSource('/Users/x/app/features/demo/a.yaml')).toBe('features/demo/a.yaml')
  })

  it('不含 features 的路径原样返回', () => {
    expect(shortenSource('whatever.yaml')).toBe('whatever.yaml')
  })
})
