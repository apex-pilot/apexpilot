<script setup lang="ts">
/**
 * 功能试验台：左侧 manifest 目录（活的完成度看板），右侧四件套详情。
 *
 * 三条设计约束：
 *
 * 1. **左栏就是完成度看板**，不另做统计页 —— 36 个功能的进度应该和功能本身长在一起，
 *    而不是去另一个页面看数字再回来找。
 * 2. **选中项写进 URL**（`?f=feature.id`），这样能把「这个功能现在什么状态」直接发给别人。
 * 3. **坏 manifest 不白屏**：解析失败的文件在顶部告警，其余功能照常可用 ——
 *    一个人写错 yaml 不该让所有人看不到试验台。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import FeatureDetail from '@/workbench/FeatureDetail.vue'
import { getFeatures } from '@/workbench/loader'
import {
  MANIFEST_STATUS_LABELS,
  MANIFEST_STATUSES,
  summarize,
  toCapabilityList,
  type FeatureManifest,
  type ManifestStatus,
} from '@/workbench/types'

/**
 * 选中项放 URL 查询参数（`?f=feature.id`），能把「这个功能现在什么状态」直接发给别人。
 * 试验台是单页应用，只需要读写一个查询参数，用原生 History API 就够。
 */
function readFeatureFromUrl(): string {
  return new URLSearchParams(window.location.search).get('f') ?? ''
}

function writeFeatureToUrl(feature: string): void {
  const url = new URL(window.location.href)
  if (url.searchParams.get('f') === feature) return
  url.searchParams.set('f', feature)
  window.history.replaceState(null, '', url)
}

const { features, errors } = getFeatures()
const summary = computed(() => summarize(features))

const search = ref('')
const statusFilter = ref<ManifestStatus | 'all'>('all')

const visible = computed(() => {
  const keyword = search.value.trim().toLowerCase()
  return features.filter((item) => {
    if (statusFilter.value !== 'all' && item.status !== statusFilter.value) return false
    if (!keyword) return true
    return (
      item.feature.toLowerCase().includes(keyword) ||
      item.title.toLowerCase().includes(keyword) ||
      item.module.toLowerCase().includes(keyword)
    )
  })
})

interface ModuleGroup {
  module: string
  items: FeatureManifest[]
  stable: number
}

/** 按模块分组，组内按状态排序（可用的排前面），组按名称排序。 */
const grouped = computed<ModuleGroup[]>(() => {
  const order: Record<ManifestStatus, number> = {
    stable: 0,
    beta: 1,
    wip: 2,
    planned: 3,
  }
  const buckets = new Map<string, FeatureManifest[]>()
  for (const item of visible.value) {
    const list = buckets.get(item.module) ?? []
    list.push(item)
    buckets.set(item.module, list)
  }
  return [...buckets.entries()]
    .map(([moduleName, items]) => ({
      module: moduleName,
      items: [...items].sort(
        (a, b) => order[a.status] - order[b.status] || a.feature.localeCompare(b.feature),
      ),
      stable: items.filter((item) => item.status === 'stable').length,
    }))
    .sort((a, b) => a.module.localeCompare(b.module))
})

// 默认选中第一个可用功能：“点一下就看到真东西”是试验台的价值所在；
// 没可用的才退到列表第一项（新仓库刚建时就是这样）。
const fallbackId =
  (features.find((item) => item.status === 'stable') ?? features[0])?.feature ?? ''

const featureIds = new Set(features.map((item) => item.feature))
const urlFeature = readFeatureFromUrl()

/**
 * URL 里的 feature 找不到时**说出来**，不静默回退。
 *
 * 静默回退的代价很实际：地址栏写 `?f=agentkit.seq-compare`（slug 拼错，真名是
 * `agentkit.replay-sequence`），页面显示的是「单 Agent 运行」，点一次运行拿到的是
 * 另一个功能的结果 —— 排查的人会以为面板接错了端点，而不是「id 拼错了」。更糟的是
 * 下面 watch(selected) 会把 URL 改写成实际显示的那个，连线索一起抹掉。
 */
const unknownFromUrl = ref<string>(urlFeature && !featureIds.has(urlFeature) ? urlFeature : '')
const selectedId = ref<string>(featureIds.has(urlFeature) ? urlFeature : fallbackId)

const selected = computed<FeatureManifest | null>(() => {
  return (
    visible.value.find((item) => item.feature === selectedId.value) ??
    visible.value[0] ??
    null
  )
})

// 选中项写进 URL：能直接分享「这个功能是什么状态」
watch(selected, (item) => {
  if (item) writeFeatureToUrl(item.feature)
})

// 浏览器前进/后退时同步选中项
function syncFromUrl(): void {
  const fromUrl = readFeatureFromUrl()
  if (!fromUrl) return
  unknownFromUrl.value = featureIds.has(fromUrl) ? '' : fromUrl
  if (featureIds.has(fromUrl)) selectedId.value = fromUrl
}

onMounted(() => window.addEventListener('popstate', syncFromUrl))
onBeforeUnmount(() => window.removeEventListener('popstate', syncFromUrl))

function selectItem(item: FeatureManifest): void {
  selectedId.value = item.feature
}

function exportCapabilities(): void {
  const payload = toCapabilityList(features)
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = 'capability-list.json'
  link.click()
  URL.revokeObjectURL(url)
}

const completionPercent = computed(() => Math.round(summary.value.completion * 100))
</script>

<template>
  <div class="wb">
    <header class="wb-head">
      <div class="wb-head__main">
        <h1 class="wb-title">功能试验台</h1>
        <p class="wb-sub">每个功能的说明、用法、可点击面板与接口模块，全部由 manifest 驱动。</p>
      </div>

      <div class="wb-stats">
        <div class="wb-progress">
          <span class="wb-progress__label">可用率</span>
          <div class="wb-progress__track" role="progressbar" :aria-valuenow="completionPercent" aria-valuemin="0" aria-valuemax="100">
            <div class="wb-progress__fill" :style="{ width: `${completionPercent}%` }" />
          </div>
          <span class="wb-progress__value">{{ completionPercent }}%</span>
        </div>
        <ul class="wb-counts">
          <li><span class="wb-counts__n">{{ summary.total }}</span> 总数</li>
          <li v-for="status in MANIFEST_STATUSES" :key="status">
            <span class="wb-counts__n">{{ summary.byStatus[status] }}</span>
            {{ MANIFEST_STATUS_LABELS[status] }}
          </li>
        </ul>
        <button type="button" class="wb-btn wb-btn--sm" @click="exportCapabilities">导出能力清单</button>
      </div>
    </header>

    <div v-if="errors.length" class="wb-alert" role="alert">
      <strong>{{ errors.length }} 个 manifest 未通过校验（其余功能不受影响）：</strong>
      <ul>
        <li v-for="error in errors" :key="error.source">
          <code>{{ error.source }}</code>
          <span v-for="problem in error.problems" :key="problem" class="wb-alert__item">{{ problem }}</span>
        </li>
      </ul>
    </div>

    <div v-if="unknownFromUrl" class="wb-alert" role="alert">
      <strong>URL 里的功能不存在：<code>{{ unknownFromUrl }}</code></strong>
      已改为显示列表中的其他功能。检查 <code>?f=</code> 后的 feature id 是否拼对
      （左栏点一下任意功能即可修正地址栏）。
    </div>

    <div class="wb-body">
      <aside class="wb-nav">
        <div class="wb-nav__tools">
          <input
            v-model="search"
            type="search"
            class="wb-input wb-input--sm"
            placeholder="搜索功能 / 模块"
          />
          <div class="wb-filter" role="tablist">
            <button
              type="button"
              role="tab"
              class="wb-filter__btn"
              :class="{ 'is-on': statusFilter === 'all' }"
              :aria-selected="statusFilter === 'all'"
              @click="statusFilter = 'all'"
            >
              全部
            </button>
            <button
              v-for="status in MANIFEST_STATUSES"
              :key="status"
              type="button"
              role="tab"
              class="wb-filter__btn"
              :class="{ 'is-on': statusFilter === status }"
              :aria-selected="statusFilter === status"
              @click="statusFilter = status"
            >
              {{ MANIFEST_STATUS_LABELS[status] }}
            </button>
          </div>
        </div>

        <nav class="wb-groups">
          <section v-for="group in grouped" :key="group.module" class="wb-group">
            <h2 class="wb-group__title">
              {{ group.module }}
              <span class="wb-group__count">{{ group.stable }}/{{ group.items.length }}</span>
            </h2>
            <button
              v-for="item in group.items"
              :key="item.feature"
              type="button"
              class="wb-item"
              :class="{ 'is-on': selected?.feature === item.feature }"
              @click="selectItem(item)"
            >
              <span class="wb-item__title">{{ item.title }}</span>
              <span class="wb-item__status" :class="`is-${item.status}`">
                {{ MANIFEST_STATUS_LABELS[item.status] }}
              </span>
            </button>
          </section>

          <p v-if="!grouped.length" class="wb-empty">没有匹配的功能。</p>
        </nav>
      </aside>

      <main class="wb-detail">
        <FeatureDetail v-if="selected" :manifest="selected" />
        <p v-else class="wb-empty">
          还没有登记任何功能。在 <code>dashboard/features/&lt;module&gt;/&lt;feature&gt;.yaml</code>
          新增一份 manifest 即可。
        </p>
      </main>
    </div>
  </div>
</template>

<style scoped>
.wb {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  padding: 16px 20px 0;
  gap: 12px;
}
.wb-head {
  display: flex;
  gap: 20px;
  align-items: flex-start;
  flex-wrap: wrap;
}
.wb-title {
  margin: 0 0 4px;
  font-size: 20px;
  font-weight: 600;
}
.wb-sub {
  margin: 0;
  font-size: 12px;
  color: var(--ant-color-text-secondary, #888);
}
.wb-stats {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 20px;
  flex-wrap: wrap;
}
.wb-progress {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
}
.wb-progress__label {
  color: var(--ant-color-text-secondary, #888);
}
.wb-progress__track {
  width: 120px;
  height: 6px;
  border-radius: 999px;
  background: var(--ant-color-fill-secondary, #f0f0f0);
  overflow: hidden;
}
.wb-progress__fill {
  height: 100%;
  background: #52c41a;
  transition: width 0.3s ease;
}
.wb-progress__value {
  font-variant-numeric: tabular-nums;
  font-weight: 600;
}
.wb-counts {
  display: flex;
  gap: 14px;
  margin: 0;
  padding: 0;
  list-style: none;
  font-size: 12px;
  color: var(--ant-color-text-secondary, #888);
}
.wb-counts__n {
  font-weight: 600;
  color: var(--ant-color-text, #222);
  margin-right: 2px;
}
.wb-alert {
  padding: 10px 12px;
  border-radius: 6px;
  background: #fff2f0;
  border: 1px solid #ffccc7;
  font-size: 12px;
  color: #a8071a;
}
.wb-alert ul {
  margin: 6px 0 0;
  padding-left: 18px;
}
.wb-alert__item {
  display: block;
  color: #cf1322;
}
.wb-body {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-columns: 280px minmax(0, 1fr);
  gap: 16px;
  padding-bottom: 16px;
}
.wb-nav {
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-height: 0;
  border-right: 1px solid var(--ant-color-border, #f0f0f0);
  padding-right: 14px;
}
.wb-nav__tools {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.wb-filter {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.wb-filter__btn {
  border: 0;
  background: var(--ant-color-fill-secondary, #f5f5f5);
  color: var(--ant-color-text-secondary, #666);
  font-size: 11px;
  padding: 3px 8px;
  border-radius: 999px;
  cursor: pointer;
}
.wb-filter__btn.is-on {
  background: var(--ant-color-primary, #1677ff);
  color: #fff;
}
.wb-groups {
  flex: 1;
  overflow: auto;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.wb-group__title {
  margin: 0 0 6px;
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  color: var(--ant-color-text-secondary, #999);
  display: flex;
  justify-content: space-between;
}
.wb-group__count {
  font-weight: 400;
}
.wb-item {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 8px;
  border: 0;
  background: transparent;
  padding: 6px 8px;
  border-radius: 6px;
  cursor: pointer;
  text-align: left;
  font-size: 13px;
}
.wb-item:hover {
  background: var(--ant-color-fill-secondary, #f5f5f5);
}
.wb-item.is-on {
  background: var(--ant-color-primary-bg, #e6f4ff);
  color: var(--ant-color-primary, #0958d9);
  font-weight: 500;
}
.wb-item__title {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.wb-item__status {
  flex: none;
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 999px;
}
.wb-item__status.is-stable {
  background: #f6ffed;
  color: #389e0d;
}
.wb-item__status.is-beta {
  background: #e6f4ff;
  color: #0958d9;
}
.wb-item__status.is-wip {
  background: #f9f0ff;
  color: #722ed1;
}
.wb-item__status.is-planned {
  background: #fff7e6;
  color: #d46b08;
}
.wb-detail {
  min-height: 0;
  overflow: auto;
  padding-right: 8px;
}
.wb-empty {
  font-size: 13px;
  color: var(--ant-color-text-secondary, #888);
}

@media (max-width: 980px) {
  .wb-body {
    grid-template-columns: 1fr;
  }
  .wb-nav {
    border-right: 0;
    border-bottom: 1px solid var(--ant-color-border, #f0f0f0);
    padding-right: 0;
    padding-bottom: 12px;
  }
}
</style>
