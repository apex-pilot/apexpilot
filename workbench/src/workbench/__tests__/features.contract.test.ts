/**
 * 真实 manifest 的契约检查（CI 入口）。
 *
 * 前面几个测试测的是「校验逻辑对不对」，这里测的是「仓库里现在的 8 份 yaml 是否真的合格」。
 * 最后一组断言最关键：**声明的成熟度必须和接入程度对得上**——
 *
 * - `stable` / `beta` 的功能必须真的接了测试器（有面板能跑），否则就是虚假完成；
 * - `planned` 必须确实没接（写 `preset: none`），否则说明状态标错了。
 *
 * 没有这组断言，「标成可用」就只是一句话，没人能拦住。
 */
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join, relative } from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, it, expect } from 'vitest'
import yaml from 'js-yaml'
import { validateManifest, type FeatureManifest } from '../types'
import { TESTER_REGISTRY, resolveTester } from '../testers/registry'

// 本文件在 dashboard/src/workbench/__tests__/，往上三层即 dashboard/
const FEATURES_DIR = fileURLToPath(new URL('../../../features', import.meta.url))

function collectYaml(dir: string): string[] {
  const out: string[] = []
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry)
    if (statSync(full).isDirectory()) {
      out.push(...collectYaml(full))
    } else if (entry.endsWith('.yaml') || entry.endsWith('.yml')) {
      out.push(full)
    }
  }
  return out
}

const files = collectYaml(FEATURES_DIR).sort()

function load(file: string): FeatureManifest {
  const source = `features/${relative(FEATURES_DIR, file)}`.replace(/\\/g, '/')
  return validateManifest(yaml.load(readFileSync(file, 'utf8')), source)
}

describe('仓库里的 manifest 契约', () => {
  it('至少登记了一条功能（否则试验台是空的）', () => {
    expect(files.length).toBeGreaterThan(0)
  })

  it('每一份都通过校验（五段齐全、errors 非空）', () => {
    for (const file of files) {
      expect(() => load(file), relative(FEATURES_DIR, file)).not.toThrow()
    }
  })

  it('feature id 全局唯一', () => {
    const ids = files.map((file) => load(file).feature)
    expect(new Set(ids).size).toBe(ids.length)
  })

  it('preset 要么是 none，要么在注册表里真实存在', () => {
    for (const file of files) {
      const manifest = load(file)
      const preset = manifest.tester.preset
      if (preset === 'none') continue
      expect(resolveTester(preset), `${manifest.feature} 声明的 preset ${preset}`).not.toBeNull()
    }
  })

  it('usage 的示例必须用字面块 |，不能用折叠标量 >', () => {
    /**
     * ``>`` 是折叠标量：换行会变成空格。用它写代码示例，界面上会得到一整行，
     * 而 manifest 本身看起来完全正常，问题要到渲染后才发现。
     *
     * 判据是**原文**而不是解析后的文本：解析后 ``|`` 与 ``>`` 都是一个字符串，
     * 分不出来；而按「是否含换行」判会误伤合法的单行 curl 与一句式说明。
     */
    for (const file of files) {
      const text = readFileSync(file, 'utf8')
      const block = text.split(/^usage:\s*$/m)[1]?.split(/^[a-zA-Z_]+:/m)[0] ?? ''
      for (const key of ['sdk', 'http'] as const) {
        const folded = new RegExp(`^\\s+${key}:\\s*>`, 'm').test(block)
        expect(
          folded,
          `${file} 的 usage.${key} 用了折叠标量 >（换行会变成空格），请改用 |`,
        ).toBe(false)
      }
    }
  })

  it('stable / beta 的功能必须接入可运行面板（不允许虚假完成）', () => {
    for (const file of files) {
      const manifest = load(file)
      if (manifest.status !== 'stable' && manifest.status !== 'beta') continue
      expect(manifest.tester.type, manifest.feature).not.toBe('raw')
      // cli 面板的命令在终端执行、不经 api 层，因此没有 preset 可解析；
      // 它的「可运行」判据是：确实给出了命令
      if (manifest.tester.type === 'cli') {
        expect(manifest.tester.commands?.length ?? 0, manifest.feature).toBeGreaterThan(0)
        continue
      }
      expect(manifest.tester.preset, manifest.feature).not.toBe('none')
      expect(resolveTester(manifest.tester.preset), manifest.feature).not.toBeNull()
    }
  })

  it('planned 的功能不应已接入面板（否则状态标错了）', () => {
    for (const file of files) {
      const manifest = load(file)
      if (manifest.status !== 'planned') continue
      expect(manifest.tester.preset, manifest.feature).toBe('none')
    }
  })

  it('related 里引用的 feature 都存在（避免链接悬空）', () => {
    const known = new Set(files.map((file) => load(file).feature))
    for (const file of files) {
      const manifest = load(file)
      for (const ref of manifest.related) {
        expect(known.has(ref), `${manifest.feature} 引用了不存在的 ${ref}`).toBe(true)
      }
    }
  })
})

describe('注册表与 manifest 的对应关系', () => {
  it('每个已登记的 preset 都能被至少一份 manifest 用上（没有僵尸 handler）', () => {
    const used = new Set(files.map((file) => load(file).tester.preset))
    for (const preset of Object.keys(TESTER_REGISTRY)) {
      expect(used.has(preset), `preset ${preset} 没有任何 manifest 引用`).toBe(true)
    }
  })
})
