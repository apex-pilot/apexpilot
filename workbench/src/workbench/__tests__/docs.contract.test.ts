/**
 * 文档漂移检测：`sdk/docs/` 必须与 manifest 逐字一致。
 *
 * 这条测试守的是「不手写第二份」这个约定本身：
 * - 有人直接改生成出来的 md → 红
 * - 改了 manifest 忘了重跑生成器 → 红
 *
 * 不这么守，文档迟早变成第二份事实源，而且过期的那份通常正是外部集成方读到的那份。
 */
import { existsSync, readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'
// 生成器是 .mjs：node 跑它、vitest 直接 import 同一份实现，避免渲染逻辑写两遍
import { OUT_DIR, loadManifests, renderDocs } from '../../../scripts/gen-docs.mjs'

interface ManifestLike {
  feature: string
  module: string
}

describe('sdk/docs 与 manifest 的一致性', () => {
  const manifests = loadManifests() as ManifestLike[]
  const files = renderDocs(manifests) as Record<string, string>

  it('每个生成文件都已提交且内容一致', () => {
    for (const [relPath, content] of Object.entries(files)) {
      const full = join(OUT_DIR, relPath)
      expect(existsSync(full), `缺少 ${relPath}：跑 npm run docs:gen`).toBe(true)
      expect(
        readFileSync(full, 'utf8'),
        `${relPath} 与 manifest 不一致：跑 npm run docs:gen`,
      ).toBe(content)
    }
  })

  it('api/ 下没有多余文件（manifest 删了但文档没跟上）', () => {
    const expected = new Set(Object.keys(files).filter((key) => key.startsWith('api/')))
    for (const entry of readdirSync(join(OUT_DIR, 'api'))) {
      expect(expected.has(`api/${entry}`), `api/${entry} 找不到对应的 manifest`).toBe(true)
    }
  })

  it('每个功能都有一条可点进去的锚点', () => {
    for (const manifest of manifests) {
      const anchor = manifest.feature.replace(/\./g, '').toLowerCase()
      expect(
        files[`api/${manifest.module}.md`],
        `${manifest.feature} 在 api/${manifest.module}.md 里缺锚点`,
      ).toContain(`<a id="${anchor}"></a>`)
    }
  })

  it('索引里的每个链接都指向存在的页面', () => {
    for (const moduleName of new Set(manifests.map((item) => item.module))) {
      expect(files['api/index.md']).toContain(`(${moduleName}.md)`)
      expect(files[`api/${moduleName}.md`], `缺 api/${moduleName}.md`).toBeTruthy()
    }
  })

  it('系统教程存在且被根 README 引用', () => {
    expect(existsSync(join(OUT_DIR, 'tutorial/README.md'))).toBe(true)
    expect(files['README.md']).toContain('tutorial/README.md')
  })
})
