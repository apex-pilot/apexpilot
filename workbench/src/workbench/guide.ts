/**
 * 「SDK 全景说明」页的协议（类型 + 校验 + 加载）。
 *
 * 与 `types.ts` 的分工：
 *
 * - `types.ts` 管**能力清单**（features/**\/*.yaml）：每项都要有面板、要能跑、要声明错误。
 * - 本文件管**导览**（guide/sdk-overview.yaml）：讲分层边界、未排期缺口、阅读顺序。
 *
 * 为什么两者不合并：能力是可数的（页面上那四个数字），导览是不可数的人话。
 * 把导览塞进 features 会让「能力总数」这个数字失去意义，也会让 G-COVER 矩阵多出
 * 一堆既不可探测、也不需要探测的条目。
 *
 * 三条设计约束：
 *
 * 1. **数字不进 yaml**。能力数、可用率、模块分布全部由 features 实时聚合 ——
 *    写死任何一处，下一次加功能它就先过期，而过期的数字比没有数字更误导。
 * 2. **路径必须可校验**。yaml 里的每个文件路径都相对仓库根，由
 *    `guide.contract.test.ts` 逐条 `existsSync`。这样重构挪文件时，这一页会先于
 *    读者的信任而报错。
 * 3. **纯逻辑与加载分离**。校验函数不碰网络、不读文件系统，vitest 能直接喂数据；
 *    只有 `loadGuide` 依赖 `import.meta.glob`。
 */

import yaml from 'js-yaml'

/** 一层架构。`boundary` 是「不能做什么」，比 `role` 更能反映真实边界。 */
export interface GuideLayer {
  name: string
  role: string
  boundary: string
  /** 该层最该先读的文件，相对仓库根。 */
  entry: string[]
}

/** 一项「该做但还没做 / 只做了一半」的缺口。明确不做的能力不在这里，在 manifest 里。 */
export interface GuideGap {
  name: string
  /** 自由文本状态，用于区分「未开始」与「部分可用」。 */
  state: string
  impact: string
  alternative: string
}

/** 一步阅读路径。`question` 是牵引这一跳的问题，没有问题的阅读顺序只是文件清单。 */
export interface GuideStep {
  title: string
  question: string
  note: string
  paths: string[]
}

/** 一条门禁命令。`proves` 写清「跑绿了能证明什么」，否则绿了也不知道守住了什么。 */
export interface GuideGate {
  name: string
  command: string
  proves: string
}

export interface SdkGuide {
  title: string
  tagline: string
  layers: GuideLayer[]
  gaps: GuideGap[]
  reading: GuideStep[]
  gates: GuideGate[]
  /** 加载来源，页面上标出来便于定位坏文件。 */
  source: string
}

export class GuideError extends Error {
  constructor(
    readonly source: string,
    readonly problems: string[],
  ) {
    super(`${source}: ${problems.join('；')}`)
    this.name = 'GuideError'
  }
}

function isNonEmptyString(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0
}

function asStringArray(value: unknown, where: string, problems: string[]): string[] {
  if (!Array.isArray(value) || value.length === 0) {
    problems.push(`${where} 必须是非空数组`)
    return []
  }
  const out: string[] = []
  value.forEach((item, index) => {
    if (!isNonEmptyString(item)) {
      problems.push(`${where}[${index}] 必须是非空字符串`)
      return
    }
    out.push(item.trim())
  })
  return out
}

/**
 * 校验一份导览。返回带 `source` 的对象；有问题一律抛 `GuideError`（不返回 half-built 对象）——
 * 少一段的分层表比报错更难发现。
 */
export function validateGuide(raw: unknown, source: string): SdkGuide {
  const problems: string[] = []
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    throw new GuideError(source, ['根节点必须是对象'])
  }
  const doc = raw as Record<string, unknown>

  if (!isNonEmptyString(doc.title)) problems.push('title 必填')
  if (!isNonEmptyString(doc.tagline)) problems.push('tagline 必填')

  const layers: GuideLayer[] = []
  if (!Array.isArray(doc.layers) || doc.layers.length === 0) {
    problems.push('layers 必须是至少一项的数组')
  } else {
    doc.layers.forEach((item, index) => {
      const where = `layers[${index}]`
      if (!item || typeof item !== 'object') {
        problems.push(`${where} 必须是对象`)
        return
      }
      const row = item as Record<string, unknown>
      if (!isNonEmptyString(row.name)) problems.push(`${where}.name 必填`)
      if (!isNonEmptyString(row.role)) problems.push(`${where}.role 必填`)
      if (!isNonEmptyString(row.boundary)) problems.push(`${where}.boundary 必填`)
      layers.push({
        name: String(row.name ?? ''),
        role: String(row.role ?? ''),
        boundary: String(row.boundary ?? ''),
        entry: asStringArray(row.entry, `${where}.entry`, problems),
      })
    })
  }

  const gaps: GuideGap[] = []
  if (!Array.isArray(doc.gaps)) {
    problems.push('gaps 必须是数组（可以为空，但字段要在）')
  } else {
    doc.gaps.forEach((item, index) => {
      const where = `gaps[${index}]`
      if (!item || typeof item !== 'object') {
        problems.push(`${where} 必须是对象`)
        return
      }
      const row = item as Record<string, unknown>
      for (const key of ['name', 'state', 'impact', 'alternative'] as const) {
        if (!isNonEmptyString(row[key])) problems.push(`${where}.${key} 必填`)
      }
      gaps.push({
        name: String(row.name ?? ''),
        state: String(row.state ?? ''),
        impact: String(row.impact ?? ''),
        alternative: String(row.alternative ?? ''),
      })
    })
  }

  const reading: GuideStep[] = []
  if (!Array.isArray(doc.reading) || doc.reading.length === 0) {
    problems.push('reading 必须是至少一步的数组')
  } else {
    doc.reading.forEach((item, index) => {
      const where = `reading[${index}]`
      if (!item || typeof item !== 'object') {
        problems.push(`${where} 必须是对象`)
        return
      }
      const row = item as Record<string, unknown>
      for (const key of ['title', 'question', 'note'] as const) {
        if (!isNonEmptyString(row[key])) problems.push(`${where}.${key} 必填`)
      }
      reading.push({
        title: String(row.title ?? ''),
        question: String(row.question ?? ''),
        note: String(row.note ?? ''),
        paths: asStringArray(row.paths, `${where}.paths`, problems),
      })
    })
  }

  const gates: GuideGate[] = []
  if (!Array.isArray(doc.gates) || doc.gates.length === 0) {
    problems.push('gates 必须是至少一条的数组')
  } else {
    doc.gates.forEach((item, index) => {
      const where = `gates[${index}]`
      if (!item || typeof item !== 'object') {
        problems.push(`${where} 必须是对象`)
        return
      }
      const row = item as Record<string, unknown>
      for (const key of ['name', 'command', 'proves'] as const) {
        if (!isNonEmptyString(row[key])) problems.push(`${where}.${key} 必填`)
      }
      gates.push({
        name: String(row.name ?? ''),
        command: String(row.command ?? ''),
        proves: String(row.proves ?? ''),
      })
    })
  }

  if (problems.length) throw new GuideError(source, problems)

  return {
    title: String(doc.title).trim(),
    tagline: String(doc.tagline).trim(),
    layers,
    gaps,
    reading,
    gates,
    source,
  }
}

/** yaml 原文，构建期内联。glob 而不是 `import x from '...yaml?raw'`：以后加第二页导览不用改代码。 */
const RAW = import.meta.glob('../../guide/**/*.yaml', {
  eager: true,
  query: '?raw',
  import: 'default',
}) as Record<string, string>

export interface GuideLoadResult {
  guide: SdkGuide | null
  error: GuideError | null
}

/** 从 glob 结果里挑出导览并校验。抽成纯函数，测试可以直接喂字符串。 */
export function loadGuide(
  raw: Record<string, string> = RAW,
  parse: (text: string) => unknown = defaultParse,
): GuideLoadResult {
  const sources = Object.keys(raw).sort()
  if (sources.length === 0) {
    return { guide: null, error: new GuideError('guide/', ['没有找到任何导览 yaml']) }
  }
  const source = sources[0].replace(/^.*\/guide\//, 'guide/')
  try {
    return { guide: validateGuide(parse(raw[sources[0]]), source), error: null }
  } catch (error) {
    if (error instanceof GuideError) return { guide: null, error }
    return { guide: null, error: new GuideError(source, [String(error)]) }
  }
}

/**
 * 解析器注入而不是写死 `yaml.load`：`js-yaml` 是 CJS 默认导出，
 * 测试里换成一个最简解析器就能只测校验逻辑，不必依赖真实 yaml 文本。
 */
function defaultParse(text: string): unknown {
  return yaml.load(text)
}

let cached: GuideLoadResult | null = null

export function getGuide(): GuideLoadResult {
  if (!cached) cached = loadGuide()
  return cached
}

export function resetGuideCache(): void {
  cached = null
}
