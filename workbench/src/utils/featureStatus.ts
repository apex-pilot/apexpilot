/**
 * 功能状态标记。
 *
 * 试验台界面上每个功能都要显式标出成熟度，**未声明即 Coming Soon**，
 * 绝不把占位伪装成可用。
 *
 * 这里只保留展示所需的枚举与文案；判定逻辑在 `workbench/types.ts` 里
 * （manifest 的 stable/beta/wip/planned 是本项目自己的口径，不与这里混用）。
 */

export type FeatureStatus = 'supported' | 'beta' | 'wip' | 'coming_soon'

export const FEATURE_STATUS_LABELS: Record<FeatureStatus, string> = {
  supported: 'Supported',
  beta: 'Beta',
  wip: '开发中',
  coming_soon: 'Coming Soon',
}

/** 色调名，由组件映射成实际 CSS 变量（不依赖任何 UI 框架的 tag 色板）。 */
export type StatusTone = 'success' | 'processing' | 'purple' | 'warning' | 'default'

export const FEATURE_STATUS_TONES: Record<FeatureStatus, StatusTone> = {
  supported: 'success',
  beta: 'processing',
  wip: 'purple',
  coming_soon: 'warning',
}
