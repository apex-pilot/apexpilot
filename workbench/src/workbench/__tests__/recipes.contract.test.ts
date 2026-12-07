/**
 * 使用方案页的契约。
 *
 * 这一页最容易出的两种错，都不是渲染错：
 *  ① `features` 里写了一个不存在的能力 id —— 点过去是空白页，而页面本身看起来好好的。
 *  ② 步骤既没有 `run` 也没有 `blockedBy` —— 点了「运行」什么都不发生，也没有解释。
 *
 * 所以这里校验的全是「内容与真实能力对不对得上」，不测 DOM。
 */
import { existsSync, readFileSync, readdirSync, statSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'
import { RECIPES } from '../recipes/catalog'

const ROOT = fileURLToPath(new URL('../../../features', import.meta.url))

/** 教程目录：方案页上「对应教程第 N 节」的跳转目标，必须真实存在。 */
const TUTORIAL_DIR = fileURLToPath(new URL('../../../../docs/tutorial', import.meta.url))

/** 真实存在的 feature id（features/*\/*.yaml 里的 `feature:` 行） */
function realFeatureIds(): Set<string> {
  const ids = new Set<string>()
  const walk = (dir: string): void => {
    for (const name of readdirSync(dir)) {
      const full = join(dir, name)
      if (statSync(full).isDirectory()) walk(full)
      else if (name.endsWith('.yaml')) {
        const line = readFileSync(full, 'utf8')
          .split('\n')
          .find((l) => l.startsWith('feature:'))
        if (line) ids.add(line.slice('feature:'.length).trim())
      }
    }
  }
  walk(ROOT)
  return ids
}

describe('使用方案的目录', () => {
  const features = realFeatureIds()

  it('至少有一条能真跑的方案（否则这一页就退化成文档）', () => {
    const runnable = RECIPES.filter((r) => r.steps.some((s) => s.run))
    expect(runnable.length).toBeGreaterThanOrEqual(4)
  })

  it('方案 id 与序号都不能重复', () => {
    expect(new Set(RECIPES.map((r) => r.id)).size).toBe(RECIPES.length)
    expect(new Set(RECIPES.map((r) => r.no)).size).toBe(RECIPES.length)
  })

  it('每个方案都有场景、取舍，且坑至少一条', () => {
    for (const r of RECIPES) {
      expect(r.scenario.length, `${r.id} 缺场景`).toBeGreaterThan(10)
      expect(r.tradeoff.length, `${r.id} 缺取舍`).toBeGreaterThan(10)
      // 只写 happy path 的方案等于没写：这条是从 guide 页的「errors 不许为空」学来的
      expect(r.pitfalls.length, `${r.id} 一条坑都没写`).toBeGreaterThanOrEqual(1)
      expect(r.chain.length, `${r.id} 没写组合链`).toBeGreaterThanOrEqual(2)
    }
  })

  it('引用的能力必须真实存在（点过去不能是空白）', () => {
    for (const r of RECIPES) {
      expect(r.features.length, `${r.id} 没关联能力`).toBeGreaterThan(0)
      for (const f of r.features) {
        expect(features.has(f), `${r.id} 引用了不存在的 feature：${f}`).toBe(true)
      }
    }
  })

  it('每个步骤要么能跑、要么写明为什么不能跑（二选一）', () => {
    for (const r of RECIPES) {
      expect(new Set(r.steps.map((s) => s.id)).size, `${r.id} 步骤 id 重复`).toBe(r.steps.length)
      expect(r.steps.length, `${r.id} 没有步骤`).toBeGreaterThanOrEqual(2)
      for (const s of r.steps) {
        expect(s.label.length, `${r.id}.${s.id} 缺标题`).toBeGreaterThan(0)
        expect(s.what.length, `${r.id}.${s.id} 缺说明`).toBeGreaterThan(5)
        // 「跳过会怎样」是勾选框的教育价值所在，不许省
        expect(s.because.length, `${r.id}.${s.id} 没写跳过会怎样`).toBeGreaterThan(5)
        const hasRun = typeof s.run === 'function'
        const hasBlocked = Boolean(s.blockedBy)
        expect(
          hasRun !== hasBlocked,
          `${r.id}.${s.id} 必须 run 与 blockedBy 恰好一个（现在是 run=${hasRun} blocked=${hasBlocked}）`,
        ).toBe(true)
      }
    }
  })

  it('叠加型方案只能有一个，且排在最后（它是叠加层，不是并列的一条路）', () => {
    const overlays = RECIPES.filter((r) => r.overlay)
    expect(overlays.length).toBe(1)
    expect(RECIPES[RECIPES.length - 1]?.overlay).toBe(true)
  })

  it('tutorial / tutorials 指向的章节必须真实存在（点过去不能 404）', () => {
    for (const r of RECIPES) {
      const links = [r.tutorial, ...(r.tutorials ?? [])].filter(Boolean) as string[]
      for (const link of links) {
        // 允许带锚点，只校验文件
        const full = join(TUTORIAL_DIR, link.split('#')[0])
        expect(existsSync(full), `${r.id} 指向不存在的教程：${link}`).toBe(true)
      }
    }
  })

  it('绝大多数方案都该标出对应教程（否则用户点完不知道该读哪一章）', () => {
    const withTutorial = RECIPES.filter((r) => r.tutorial)
    // 允许个别方案没有对应章节（比如叠加层横跨多章），但不应成为普遍情况
    expect(withTutorial.length).toBeGreaterThanOrEqual(RECIPES.length - 2)
  })
})
