/**
 * manifest 加载：把 `features/**\/*.yaml` 读成 `FeatureManifest[]`。
 *
 * 用 Vite 的 `import.meta.glob` + `?raw` 在构建期把文件内容内联进来，运行时只做
 * `yaml.load`。这样 dev 下改 yaml 立即生效、prod 不多一次请求，也不用把 yaml
 * 塞进 public 目录再 fetch。
 *
 * **坏 manifest 不抛给页面**：单个文件写错不该让整个试验台白屏。加载结果是
 * `{ features, errors }`，页面把 errors 渲染成顶部告警条，其余功能照常可用。
 */
import yaml from 'js-yaml'
import { ManifestError, validateManifest, type FeatureManifest } from './types'

/** 构建期内联的全部 yaml 原文，键是相对本文件的路径。 */
const RAW_FEATURES = import.meta.glob('../../features/**/*.yaml', {
  eager: true,
  query: '?raw',
  import: 'default',
}) as Record<string, string>

export interface LoadResult {
  features: FeatureManifest[]
  errors: ManifestError[]
}

/** 把 glob 路径裁成 `features/<module>/<file>.yaml`，报错信息里更好认。 */
export function shortenSource(path: string): string {
  const index = path.indexOf('/features/')
  return index >= 0 ? `features/${path.slice(index + '/features/'.length)}` : path
}

/**
 * 解析并校验全部 manifest。
 *
 * ``raw`` 可注入，便于测试不依赖真实文件。
 */
export function loadFeatures(raw: Record<string, string> = RAW_FEATURES): LoadResult {
  const features: FeatureManifest[] = []
  const errors: ManifestError[] = []

  for (const path of Object.keys(raw).sort()) {
    const source = shortenSource(path)
    try {
      const parsed = yaml.load(raw[path])
      features.push(validateManifest(parsed, source))
    } catch (error) {
      if (error instanceof ManifestError) {
        errors.push(error)
      } else {
        errors.push(new ManifestError(source, [error instanceof Error ? error.message : String(error)]))
      }
    }
  }

  // 同一 feature id 出现两次：两份 manifest 的 usage/errors 会互相覆盖，必须报出来
  const seen = new Map<string, string>()
  for (const item of features) {
    const previous = seen.get(item.feature)
    if (previous) {
      errors.push(new ManifestError(item.source, [`feature id ${item.feature} 与 ${previous} 重复`]))
    } else {
      seen.set(item.feature, item.source)
    }
  }

  return { features, errors }
}

let cached: LoadResult | null = null

/** 页面用的一次性加载（yaml 是构建期常量，重复解析没有意义）。 */
export function getFeatures(): LoadResult {
  if (!cached) cached = loadFeatures()
  return cached
}

/** 测试里换一份数据时清缓存。 */
export function resetFeatureCache(): void {
  cached = null
}
