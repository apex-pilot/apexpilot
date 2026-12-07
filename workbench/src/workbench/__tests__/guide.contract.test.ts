/**
 * 「SDK 全景说明」页的契约检查。
 *
 * 这一页最容易出的问题不是排版，是**说得对但已经过期**：
 * 文件被挪走了、包被改名了、缺口写着「未开始」而实际做完了。
 * 三种都靠人肉 review 拦不住，所以这里把它们变成断言：
 *
 * 1. 每个声明的文件路径必须真实存在（`sdk/` 下的路径逐条 stat）。
 * 2. 每个分层名必须对应 `src/apexpilot/` 下的真实包目录（`cli + contract` 拆开算）。
 * 3. 导览目录不能被能力清单的加载器扫到 —— 否则一份说明会混进「能力总数」。
 *
 * 反过来的约束（能力数不许写死）由设计保证：数字全部由 features 实时聚合，
 * 这份 yaml 里根本没有能写死的地方。
 */
import { existsSync, readFileSync, readdirSync, statSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, it, expect } from 'vitest'
import yaml from 'js-yaml'
import { GuideError, loadGuide, validateGuide } from '../guide'

// 4 级在两种布局下都指向「包含 workbench/ 的那一层」：主仓库里是 sdk/，
// SDK 独立仓库里就是仓库根。别写 5 级——那在独立仓库里直接越界到仓库外。
const REPO_ROOT = fileURLToPath(new URL('../../../../', import.meta.url))
const GUIDE_FILE = join(REPO_ROOT, 'workbench', 'guide', 'sdk-overview.yaml')
const SDK_PKG = join(REPO_ROOT, 'apexpilot-framework', 'src', 'apexpilot')

/**
 * 导览 yaml 里的路径按主仓库根书写（`sdk/apexpilot-framework/...`）。
 * SDK 独立仓库里没有 `sdk/` 这一层，所以两种前缀都试一次——否则同一份数据
 * 在两种布局下必有一种解析不到，而这不是数据写错，是布局差异。
 */
function resolveGuidePath(relative: string): string | null {
  const candidates = [
    join(REPO_ROOT, relative),
    join(REPO_ROOT, relative.replace(/^sdk\//, '')),
  ]
  return candidates.find((candidate) => existsSync(candidate)) ?? null
}

function loadReal() {
  return validateGuide(yaml.load(readFileSync(GUIDE_FILE, 'utf8')), 'guide/sdk-overview.yaml')
}

describe('导览 manifest 的契约', () => {
  it('磁盘上的导览能通过校验', () => {
    expect(() => loadReal()).not.toThrow()
  })

  it('声明的每个文件路径都真实存在（相对仓库根）', () => {
    const guide = loadReal()
    const paths = [
      ...guide.layers.flatMap((layer) => layer.entry),
      ...guide.reading.flatMap((step) => step.paths),
    ]
    expect(paths.length).toBeGreaterThan(0)
    for (const path of paths) {
      expect(path.startsWith('sdk/') || path.startsWith('docs/'), path).toBe(true)
      const resolved = resolveGuidePath(path)
      expect(resolved, `路径不存在：${path}`).not.toBeNull()
      // 目录也算存在，但导览承诺的是「读这个文件」，所以必须是文件
      expect(statSync(resolved as string).isFile(), `不是文件：${path}`).toBe(true)
    }
  })

  it('每个分层名都对应真实的包目录', () => {
    const guide = loadReal()
    const packages = readdirSync(SDK_PKG).filter((entry) =>
      statSync(join(SDK_PKG, entry)).isDirectory(),
    )
    for (const layer of guide.layers) {
      // `cli + contract` 这种写法是给读者看的合并层，拆开逐个查
      const names = layer.name.split('+').map((part) => part.trim())
      for (const name of names) {
        expect(packages, `${layer.name} 里的 ${name} 不是 src/apexpilot 下的包`).toContain(name)
      }
    }
  })

  it('缺口必须给出替代方案，且状态只有两种口径', () => {
    const guide = loadReal()
    for (const gap of guide.gaps) {
      expect(gap.alternative.length, `${gap.name} 缺替代方案`).toBeGreaterThan(0)
      expect(['未开始', '部分可用'], gap.name).toContain(gap.state)
    }
  })

  it('阅读路径每步都带一个可回答的问题（不是文件清单）', () => {
    const guide = loadReal()
    for (const step of guide.reading) {
      expect(step.question.endsWith('？'), step.title).toBe(true)
    }
  })

  it('导览目录不会被能力清单扫到（否则会污染能力总数）', () => {
    const guideDir = join(REPO_ROOT, 'workbench', 'guide')
    const featuresDir = join(REPO_ROOT, 'workbench', 'features')
    expect(existsSync(guideDir)).toBe(true)
    // 两个目录是兄弟：features 的递归扫描不可能扫进 guide
    expect(guideDir.startsWith(featuresDir)).toBe(false)
  })
})

describe('导览校验逻辑', () => {
  const base = {
    title: 't',
    tagline: 'g',
    layers: [{ name: 'kernel', role: 'r', boundary: 'b', entry: ['sdk/x.py'] }],
    gaps: [{ name: 'n', state: '未开始', impact: 'i', alternative: 'a' }],
    reading: [{ title: 't', question: 'q？', note: 'n', paths: ['sdk/y.py'] }],
    gates: [{ name: 'n', command: 'c', proves: 'p' }],
  }

  it('合法输入原样通过', () => {
    const guide = validateGuide(base, 'src')
    expect(guide.layers).toHaveLength(1)
    expect(guide.source).toBe('src')
  })

  it('缺 title / tagline 报错', () => {
    expect(() => validateGuide({ ...base, title: '' }, 'src')).toThrow(GuideError)
    expect(() => validateGuide({ ...base, tagline: '   ' }, 'src')).toThrow(GuideError)
  })

  it('layers / reading / gates 为空时报错（空导览等于没有导览）', () => {
    expect(() => validateGuide({ ...base, layers: [] }, 'src')).toThrow(GuideError)
    expect(() => validateGuide({ ...base, reading: [] }, 'src')).toThrow(GuideError)
    expect(() => validateGuide({ ...base, gates: [] }, 'src')).toThrow(GuideError)
  })

  it('entry 为空数组时报错', () => {
    expect(() =>
      validateGuide({ ...base, layers: [{ ...base.layers[0], entry: [] }] }, 'src'),
    ).toThrow(GuideError)
  })

  it('缺口字段缺失时报错', () => {
    expect(() => validateGuide({ ...base, gaps: [{ name: 'n' }] }, 'src')).toThrow(GuideError)
  })

  it('一次报全部问题，而不是第一个就抛', () => {
    try {
      validateGuide({ ...base, title: '', tagline: '', layers: [] }, 'src')
      throw new Error('应该抛错')
    } catch (error) {
      expect(error).toBeInstanceOf(GuideError)
      expect((error as GuideError).problems.length).toBeGreaterThanOrEqual(3)
    }
  })

  it('loadGuide：没有 yaml 时给出可读错误而不是白屏', () => {
    const result = loadGuide({}, () => ({}))
    expect(result.guide).toBeNull()
    expect(result.error).toBeInstanceOf(GuideError)
  })

  it('loadGuide：解析器抛错时也收敛成 GuideError', () => {
    const result = loadGuide({ '/x/guide/a.yaml': 'bad' }, () => {
      throw new Error('boom')
    })
    expect(result.error?.source).toBe('guide/a.yaml')
    expect(result.error?.problems[0]).toContain('boom')
  })

  it('loadGuide：正常解析并记住来源', () => {
    const result = loadGuide({ '/x/guide/a.yaml': 'raw' }, () => base)
    expect(result.error).toBeNull()
    expect(result.guide?.source).toBe('guide/a.yaml')
  })
})
