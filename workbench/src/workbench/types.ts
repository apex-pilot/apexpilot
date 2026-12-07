/**
 * 功能试验台的 manifest 协议（类型 + 校验 + 聚合）。
 *
 * 这里是**纯逻辑**：不碰文件系统、不 glob、不读网络 —— 所以能被 vitest 直接测，
 * 也能被 CI 的校验脚本复用（yaml 五段齐全、errors 至少一条）。
 *
 * 两个契约值得单独说明：
 *
 * 1. **manifest 的 status 与 UI 徽标状态是两套词汇**。manifest 用
 *    `stable/beta/wip/planned`（描述实现成熟度），UI 用
 *    `supported/beta/wip/coming_soon/disabled`（描述「能不能依赖」）。
 *    映射在 `MANIFEST_TO_FEATURE_STATUS` 一处做完，页面里不再各自判断。
 * 2. **errors 不允许为空**。每个功能必须声明「至少一个可复现的异常输入」，
 *    否则试验台只能演示 happy path，等于没有验证错误路径。
 */
import type { FeatureStatus } from '../utils/featureStatus'

/** 实现成熟度。与 UI 徽标的 supported/beta/coming_soon 不是同一套。 */
export type ManifestStatus = 'stable' | 'beta' | 'wip' | 'planned'

/**
 * 试验台的测试器类型。
 *
 * 共用少数几类：类型一多，每个功能都会发明自己的面板，试验台就退化成散页。
 *
 * 判断能不能加新类的标准不是「数量」，而是**它能不能是数据驱动的统一面板**：
 * 形状由 manifest 字段决定、不给单个功能定制，就加；否则宁可先标 raw。
 *
 * - `form` / `stream` / `chat`：调后端，形状由 inputs 与 preset 决定
 * - `cli`：命令在终端执行，面板只负责展示与复制，内容由 commands 决定
 * - `raw`：兜底，明确表示「还没有面板」
 */
export type TesterType = 'form' | 'stream' | 'chat' | 'cli' | 'raw'

export const MANIFEST_STATUSES: readonly ManifestStatus[] = [
  'stable',
  'beta',
  'wip',
  'planned',
] as const

export const TESTER_TYPES: readonly TesterType[] = [
  'form',
  'stream',
  'chat',
  'cli',
  'raw',
] as const

/** 给界面的中文标签。徽标本身用英文（与既有 36 个页面一致），这里补充说明性文字。 */
export const MANIFEST_STATUS_LABELS: Record<ManifestStatus, string> = {
  stable: '可用',
  beta: '灰度',
  wip: '开发中',
  planned: '规划中',
}

/** manifest 状态 → UI 徽标状态。唯一映射点。 */
export const MANIFEST_TO_FEATURE_STATUS: Record<ManifestStatus, FeatureStatus> = {
  stable: 'supported',
  beta: 'beta',
  wip: 'wip',
  planned: 'coming_soon',
}

export interface FeatureField {
  name: string
  /** 人读的类型描述，如 `string` / `array<TaskItem>` / `enum(completed|failed)` */
  type: string
  required?: boolean
  description?: string
  example?: unknown
}

export interface FeatureErrorCase {
  /** 错误码，与后端响应体一致，便于用户拿它去查日志 */
  code: string
  message: string
  /** 怎么复现：面板上要能照着这个触发 */
  trigger: string
}

export interface FeatureDescription {
  /** 是什么 */
  what: string
  /** 解决什么问题 */
  why: string
  /** 明确不做什么 —— 比「能做什么」更能防止误用 */
  notDoing: string
}

export interface FeatureUsage {
  /** 可直接复制运行的 SDK 片段 */
  sdk: string
  /** 可直接复制运行的 HTTP 片段 */
  http: string
}

export interface FeatureTester {
  type: TesterType
  /**
   * 测试器注册表里的键（见 `testers/registry.ts`）。
   *
   * manifest 只声明「用哪个 preset」，不写代码：这样 yaml 是纯数据，
   * 而真实调用永远经过 `src/api/*.ts`（四件套第④件的强制点）。
   */
  preset: string
  /**
   * `cli` 类型专用：要在终端里执行的命令，每项一行。
   *
   * 放 manifest 而不是组件里：命令是这个功能的事实，与 inputs / outputs 同级。
   * 写进组件就变成「只有试验台知道怎么用」，光读 yaml 的人看不到。
   */
  commands?: string[]
}

export interface FeatureManifest {
  /** 稳定标识，如 `tasks.list` */
  feature: string
  title: string
  /** 归属模块，用于左栏分组与能力清单聚合 */
  module: string
  status: ManifestStatus
  description: FeatureDescription
  usage: FeatureUsage
  inputs: FeatureField[]
  outputs: FeatureField[]
  errors: FeatureErrorCase[]
  tester: FeatureTester
  related: string[]
  /** 来源文件，仅用于诊断（不由 yaml 提供） */
  source: string
}

/** manifest 顶层必填键。与实施方案 §7.5 一一对应。 */
export const REQUIRED_MANIFEST_KEYS = [
  'feature',
  'title',
  'module',
  'status',
  'description',
  'usage',
  'inputs',
  'outputs',
  'errors',
  'tester',
  'related',
] as const

export class ManifestError extends Error {
  constructor(
    public readonly source: string,
    public readonly problems: string[],
  ) {
    super(`${source} 的 manifest 不合法：\n  ${problems.join('\n  ')}`)
    this.name = 'ManifestError'
  }
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function requireText(obj: Record<string, unknown>, key: string, problems: string[]): string {
  const value = obj[key]
  if (typeof value !== 'string' || !value.trim()) {
    problems.push(`${key} 必须是非空字符串`)
    return ''
  }
  return value.trim()
}

function requireTextArray(
  obj: Record<string, unknown>,
  key: string,
  problems: string[],
  { minItems = 0 }: { minItems?: number } = {},
): unknown[] {
  const value = obj[key]
  if (!Array.isArray(value)) {
    problems.push(`${key} 必须是数组`)
    return []
  }
  if (value.length < minItems) {
    problems.push(`${key} 至少要有 ${minItems} 项（当前 ${value.length}）`)
  }
  return value
}

/**
 * 校验并规范化一份 manifest。**一次把所有问题列全**，不要挤牙膏——
 * 改 yaml 的人应该一眼看到全部缺什么，而不是改一条跑一次。
 */
export function validateManifest(raw: unknown, source: string): FeatureManifest {
  const problems: string[] = []
  if (!isPlainObject(raw)) {
    throw new ManifestError(source, ['根节点必须是对象'])
  }

  for (const key of REQUIRED_MANIFEST_KEYS) {
    if (!(key in raw)) problems.push(`缺少必填段 ${key}`)
  }

  const feature = requireText(raw, 'feature', problems)
  const title = requireText(raw, 'title', problems)
  const moduleName = requireText(raw, 'module', problems)

  const status = raw.status
  if (!MANIFEST_STATUSES.includes(status as ManifestStatus)) {
    problems.push(`status 必须是 ${MANIFEST_STATUSES.join(' / ')} 之一，当前为 ${String(status)}`)
  }

  const descriptionRaw = raw.description
  let description: FeatureDescription = { what: '', why: '', notDoing: '' }
  if (!isPlainObject(descriptionRaw)) {
    problems.push('description 必须是对象（what / why / notDoing）')
  } else {
    description = {
      what: requireText(descriptionRaw, 'what', problems),
      why: requireText(descriptionRaw, 'why', problems),
      notDoing: requireText(descriptionRaw, 'notDoing', problems),
    }
    for (const key of ['what', 'why', 'notDoing'] as const) {
      if (!(key in descriptionRaw)) problems.push(`description 缺少 ${key}`)
    }
  }

  const usageRaw = raw.usage
  let usage: FeatureUsage = { sdk: '', http: '' }
  if (!isPlainObject(usageRaw)) {
    problems.push('usage 必须是对象（sdk / http）')
  } else {
    usage = {
      sdk: requireText(usageRaw, 'sdk', problems),
      http: requireText(usageRaw, 'http', problems),
    }
  }

  const inputs = requireTextArray(raw, 'inputs', problems) as FeatureField[]
  const outputs = requireTextArray(raw, 'outputs', problems) as FeatureField[]
  // 至少一个异常输入：否则面板只能演示 happy path，错误路径等于没验。
  const errors = requireTextArray(raw, 'errors', problems, {
    minItems: 1,
  }) as FeatureErrorCase[]

  for (const [index, field] of inputs.entries()) {
    if (!isPlainObject(field)) {
      problems.push(`inputs[${index}] 必须是对象`)
      continue
    }
    if (typeof field.name !== 'string' || !field.name.trim()) {
      problems.push(`inputs[${index}] 缺少 name`)
    }
    if (typeof field.type !== 'string' || !field.type.trim()) {
      problems.push(`inputs[${index}] 缺少 type`)
    }
  }
  for (const [index, field] of outputs.entries()) {
    if (!isPlainObject(field)) problems.push(`outputs[${index}] 必须是对象`)
  }
  for (const [index, item] of errors.entries()) {
    if (!isPlainObject(item)) {
      problems.push(`errors[${index}] 必须是对象`)
      continue
    }
    for (const key of ['code', 'message', 'trigger'] as const) {
      if (typeof item[key] !== 'string' || !(item[key] as string).trim()) {
        problems.push(`errors[${index}] 缺少 ${key}`)
      }
    }
  }

  const testerRaw = raw.tester
  let tester: FeatureTester = { type: 'raw', preset: '' }
  if (!isPlainObject(testerRaw)) {
    problems.push('tester 必须是对象（type / preset）')
  } else {
    const type = testerRaw.type
    if (!TESTER_TYPES.includes(type as TesterType)) {
      problems.push(`tester.type 必须是 ${TESTER_TYPES.join(' / ')} 之一，当前为 ${String(type)}`)
    }
    tester = {
      type: (type as TesterType) ?? 'raw',
      preset: requireText(testerRaw, 'preset', problems),
    }

    // cli 面板全靠 commands 渲染：没命令就是一张空面板，必须在加载期拦住
    if (tester.type === 'cli') {
      const commands = testerRaw.commands
      if (!Array.isArray(commands) || commands.length === 0) {
        problems.push('tester.type 为 cli 时，commands 必须是非空数组')
      } else if (commands.some((item) => typeof item !== 'string' || !item.trim())) {
        problems.push('tester.commands 里每一项都必须是非空字符串')
      } else {
        tester.commands = commands.map((item) => String(item).trim())
      }
    }
  }

  const relatedRaw = raw.related
  if (!Array.isArray(relatedRaw)) {
    problems.push('related 必须是数组（可以为空数组）')
  }

  if (problems.length) {
    throw new ManifestError(source, problems)
  }

  return {
    feature,
    title,
    module: moduleName,
    status: status as ManifestStatus,
    description,
    usage,
    inputs,
    outputs,
    errors,
    tester,
    related: (relatedRaw as string[]) ?? [],
    source,
  }
}

export interface ModuleSummary {
  module: string
  total: number
  stable: number
  beta: number
  wip: number
  planned: number
}

export interface CapabilitySummary {
  total: number
  byStatus: Record<ManifestStatus, number>
  modules: ModuleSummary[]
  /** 可用率 = stable / total。看板上的主指标。 */
  completion: number
}

/** 聚合完成度。左栏的「活的完成度看板」就是这个函数的输出。 */
export function summarize(features: FeatureManifest[]): CapabilitySummary {
  const byStatus: Record<ManifestStatus, number> = {
    stable: 0,
    beta: 0,
    wip: 0,
    planned: 0,
  }
  const modules = new Map<string, ModuleSummary>()

  for (const item of features) {
    byStatus[item.status] += 1
    let bucket = modules.get(item.module)
    if (!bucket) {
      bucket = {
        module: item.module,
        total: 0,
        stable: 0,
        beta: 0,
        wip: 0,
        planned: 0,
      }
      modules.set(item.module, bucket)
    }
    bucket.total += 1
    bucket[item.status] += 1
  }

  const total = features.length
  return {
    total,
    byStatus,
    modules: [...modules.values()].sort((a, b) => a.module.localeCompare(b.module)),
    completion: total === 0 ? 0 : byStatus.stable / total,
  }
}

export interface CapabilityListItem {
  id: string
  title: string
  module: string
  /** 稳定性，直接给集成方看 */
  stability: ManifestStatus
  /** 声明了哪些输入；集成方据此判断能否直接接 */
  inputs: string[]
  /** 限制说明：把 notDoing 与错误码一起给出，避免只写「支持什么」 */
  limitations: string[]
}

export interface CapabilityList {
  schema_version: number
  generated_at: string
  totals: { total: number; by_status: Record<ManifestStatus, number>; completion: number }
  modules: ModuleSummary[]
  capabilities: CapabilityListItem[]
}

/**
 * 能力清单导出。**由 manifest 聚合生成，禁止手写第二份**——
 * 手写的那份一定会和实现漂移，然后集成方按错的文档接。
 */
export function toCapabilityList(
  features: FeatureManifest[],
  now: Date = new Date(),
): CapabilityList {
  const summary = summarize(features)
  return {
    schema_version: 1,
    generated_at: now.toISOString(),
    totals: {
      total: summary.total,
      by_status: summary.byStatus,
      completion: Number(summary.completion.toFixed(4)),
    },
    modules: summary.modules,
    capabilities: [...features]
      .sort((a, b) => a.feature.localeCompare(b.feature))
      .map((item) => ({
        id: item.feature,
        title: item.title,
        module: item.module,
        stability: item.status,
        inputs: item.inputs.map((field) => `${field.name}: ${field.type}`),
        limitations: [
          `不做：${item.description.notDoing}`,
          ...item.errors.map((err) => `${err.code} — ${err.message}`),
        ],
      })),
  }
}
