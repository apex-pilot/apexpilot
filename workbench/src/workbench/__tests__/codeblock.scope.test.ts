/**
 * CodeBlock 的作用域守卫。
 *
 * 背景：``.code-line`` 是 ``v-html`` 注入的元素，拿不到 scoped 的 ``data-v-*`` 属性。
 * 一旦把它的样式写成普通选择器，规则**完全不生效**——所有代码行被当 inline 拼成一行，
 * 换行折叠成空格。这个故障特别具有欺骗性：
 *
 * - 数据侧是好的（``usage.sdk: |`` 字面块保留了换行）；
 * - 配色是对的（``.hljs-*`` 本来就写在 ``:deep()`` 里）；
 * - 于是第一反应总是「YAML 里的换行丢了」，去改 manifest —— 改多少遍都没用。
 *
 * 这类「静默不生效」的样式没法靠渲染测试稳定捕获（需要真实布局），
 * 所以这里直接读组件源码做静态断言：凡指向 v-html 内容的选择器，必须在 ``:deep()`` 里。
 */
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'

const COMPONENT = fileURLToPath(new URL('../../components/CodeBlock.vue', import.meta.url))
const DETAIL = fileURLToPath(new URL('../FeatureDetail.vue', import.meta.url))
const source = readFileSync(COMPONENT, 'utf8')

/** 取出 `<style scoped>` 的内容。找不到就说明组件结构变了，测试要跟着改。 */
function scopedStyle(): string {
  const match = source.match(/<style scoped>([\s\S]*?)<\/style>/)
  expect(match, 'CodeBlock.vue 里找不到 <style scoped>').not.toBeNull()
  return match![1]
}

/** 拆成「选择器 -> 声明体」的规则列表，跳过注释与 @media 外壳。 */
function rules(css: string): { selector: string; body: string }[] {
  const stripped = css.replace(/\/\*[\s\S]*?\*\//g, '')
  const out: { selector: string; body: string }[] = []
  for (const chunk of stripped.split('}')) {
    const index = chunk.indexOf('{')
    if (index === -1) continue
    out.push({ selector: chunk.slice(0, index).trim(), body: chunk.slice(index + 1) })
  }
  return out
}

describe('CodeBlock 的 scoped 样式', () => {
  it('v-html 生成元素的选择器必须写在 :deep() 里', () => {
    const offenders = rules(scopedStyle())
      // v-html 注入的元素只有两类：代码行与高亮 token
      .filter((rule) => /\.code-line|\.hljs-/.test(rule.selector))
      .filter((rule) => !rule.selector.includes(':deep('))
      .map((rule) => rule.selector)

    expect(
      offenders,
      `这些选择器指向 v-html 内容但没用 :deep()，样式不会生效：${offenders.join(' / ')}`,
    ).toEqual([])
  })

  it('每一行都要是块级（否则换行会被折叠成空格）', () => {
    const lineRule = rules(scopedStyle()).find((rule) =>
      rule.selector.includes(':deep(.code-line)'),
    )
    expect(lineRule, '缺少 :deep(.code-line) 规则').toBeDefined()
    expect(lineRule!.body).toMatch(/display:\s*block/)
    expect(lineRule!.body).toMatch(/white-space:\s*pre/)
  })

  it('行号计数器在模板元素上初始化（scoped 能作用到 code）', () => {
    const codeRule = rules(scopedStyle()).find((rule) => rule.selector === 'code')
    expect(codeRule?.body).toMatch(/counter-reset:\s*code-line/)
  })
})

describe('用法示例的容器（FeatureDetail.fd-code）', () => {
  /** 取出某个选择器的规则体。找不到就是结构变了，测试要跟着改。 */
  function ruleBody(css: string, selector: string): string {
    const start = css.indexOf(`${selector} {`)
    expect(start, `找不到 ${selector} 规则`).toBeGreaterThan(-1)
    const end = css.indexOf('}', start)
    return css.slice(start, end)
  }

  const css = readFileSync(DETAIL, 'utf8')

  it('不锁固定高度、不隐藏溢出（否则示例被裁掉且无法滚动）', () => {
    /**
     * 曾经的写法是 ``height: 180px`` + ``overflow: hidden``：30 行的示例只露出前 8 行，
     * 剩下的既看不见也滚不到。用法示例的全部价值就是「能读全」，版面整齐不值得用这个换。
     *
     * 注意只禁**固定** height：``max-height`` 配 ``overflow: auto`` 是合理的长示例兜底。
     */
    const body = ruleBody(css, '.fd-code')
    expect(body, '固定高度会把示例裁掉').not.toMatch(/(^|[^-])height:\s*\d+px/)
    expect(body, 'overflow:hidden 会让被裁掉的部分无法滚动').not.toMatch(/overflow:\s*hidden/)
  })

  it('不再叠一层边框（CodeBlock 自己已有）', () => {
    expect(ruleBody(css, '.fd-code')).not.toMatch(/border:\s*1px/)
  })
})
