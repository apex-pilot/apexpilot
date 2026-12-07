<script setup lang="ts">
/**
 * SDK 全景说明页。
 *
 * 回答四个问题，顺序就是读者的顺序：
 *   ① 现在有什么、完整度多少（数字从 features 实时聚合，不写死）
 *   ② 架构怎么分层、每层的边界在哪（来自 guide yaml）
 *   ③ 还缺什么：未排期缺口（人写的判断）
 *   ④ 源码从哪读起（每一步都带「看完能回答什么问题」）
 *
 * 三条设计约束：
 *
 * 1. **数字与文案分家**。数字来自 `features/**\/*.yaml`，文案来自 `guide/sdk-overview.yaml`；
 *    这一页自己不留任何一处会过期的常量。
 * 2. **坏 yaml 不白屏**。导览解析失败只影响本页顶部告警，能力表格照常显示 ——
 *    能力数据的加载路径与导览完全独立。
 * 3. **章节可跳转**。这是一份长文而不是仪表盘；左侧目录用 scrollIntoView 而不是
 *    路由，免得为一页说明引入路由。
 */
import { computed } from 'vue'
import { getFeatures } from '@/workbench/loader'
import { getGuide } from '@/workbench/guide'
import { summarize, type FeatureManifest } from '@/workbench/types'

const { features, errors } = getFeatures()
const { guide, error: guideError } = getGuide()

const summary = computed(() => summarize(features))

/** 可用率 = stable / 总条目。 */
const completionText = computed(() => `${Math.round(summary.value.completion * 100)}%`)

const promised = computed(() => summary.value.total)

/** 已实现能力按模块分组，模块内保持 yaml 里的顺序（即读者关心的顺序）。 */
const implemented = computed(() => {
  const buckets = new Map<string, FeatureManifest[]>()
  for (const item of features) {
    if (item.status !== 'stable' && item.status !== 'beta') continue
    const list = buckets.get(item.module) ?? []
    list.push(item)
    buckets.set(item.module, list)
  }
  return [...buckets.entries()]
    .sort((a, b) => a[0].localeCompare(b[0]))
    .map(([module, items]) => ({ module, items }))
})

interface Section {
  id: string
  label: string
}

const SECTIONS: Section[] = [
  { id: 'gp-progress', label: '完整度' },
  { id: 'gp-layers', label: '架构分层' },
  { id: 'gp-done', label: '已实现' },
  { id: 'gp-gap', label: '未排期缺口' },
  { id: 'gp-reading', label: '源码阅读' },
  { id: 'gp-gates', label: '门禁' },
]

function jump(id: string): void {
  document.getElementById(id)?.scrollIntoView({ behavior: 'smooth', block: 'start' })
}
</script>

<template>
  <div class="gp">
    <!-- ① 定位与关键数字 -->
    <header class="gp-hero">
      <div class="gp-hero__main">
        <h1 class="gp-title">{{ guide?.title ?? 'SDK 全景说明' }}</h1>
        <p class="gp-tagline">
          {{ guide?.tagline ?? '导览文件未加载，下方能力数据仍然有效。' }}
        </p>
      </div>
      <dl class="gp-kpi">
        <div class="gp-kpi__item">
          <dt>功能探测项</dt>
          <dd>{{ summary.total }}</dd>
        </div>
        <div class="gp-kpi__item">
          <dt>可用</dt>
          <dd class="is-ok">{{ summary.byStatus.stable }}</dd>
        </div>
        <div class="gp-kpi__item">
          <dt>承诺可用率</dt>
          <dd>{{ completionText }}</dd>
        </div>
      </dl>
      <nav class="gp-toc" aria-label="章节跳转">
        <button
          v-for="section in SECTIONS"
          :key="section.id"
          type="button"
          class="gp-toc__link"
          @click="jump(section.id)"
        >
          {{ section.label }}
        </button>
      </nav>
    </header>

    <div v-if="guideError || errors.length" class="gp-alert">
      <strong>数据源有问题（页面其余部分照常可用）</strong>
      <ul>
        <li v-if="guideError">
          {{ guideError.source }}：{{ guideError.problems.join('；') }}
        </li>
        <li v-for="item in errors" :key="item.source">
          {{ item.source }}：{{ item.problems.join('；') }}
        </li>
      </ul>
    </div>

    <!-- ② 完整度：按模块拆，避免一个总数掩盖掉某个模块全是空壳 -->
    <section id="gp-progress" class="gp-block">
      <h2 class="gp-block__title">完整度：{{ summary.byStatus.stable }} / {{ promised }} 项能力可用</h2>
      <p class="gp-note gp-note--warn">
        口径说明：本页按<strong>逐项功能探测</strong>统计（{{ summary.total }} 份 manifest）。
        <code>sdk/docs/README.md</code> 由同一批 manifest 生成，数字与本页一致。
      </p>
      <table class="gp-table">
        <thead>
          <tr>
            <th>模块</th>
            <th class="num">条目</th>
            <th class="num">可用</th>
            <th>可用占比</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in summary.modules" :key="row.module">
            <td><code>{{ row.module }}</code></td>
            <td class="num">{{ row.total }}</td>
            <td class="num">{{ row.stable }}</td>
            <td>
              <div class="gp-bar">
                <i :style="{ width: `${Math.round((row.stable / row.total) * 100)}%` }" />
                <span>{{ Math.round((row.stable / row.total) * 100) }}%</span>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </section>

    <!-- ③ 架构分层 -->
    <section v-if="guide" id="gp-layers" class="gp-block">
      <h2 class="gp-block__title">架构分层：{{ guide.layers.length }} 层，依赖只能向下</h2>
      <p class="gp-note">
        <code>kernel</code> 不 import 任何内部包，<code>agentkit</code> 只依赖 <code>kernel</code>，
        <code>gateway</code> 与 <code>modules</code> 依次向上。每层的 <strong>边界</strong>
        比职责更值得先读——它写着这层不被允许做什么。
      </p>
      <ol class="gp-layers">
        <li v-for="(layer, index) in guide.layers" :key="layer.name" class="gp-layer">
          <div class="gp-layer__head">
            <span class="gp-layer__index">{{ String(index + 1).padStart(2, '0') }}</span>
            <code class="gp-layer__name">{{ layer.name }}</code>
          </div>
          <p class="gp-layer__role">{{ layer.role }}</p>
          <p class="gp-layer__boundary"><span>边界</span>{{ layer.boundary }}</p>
          <ul class="gp-files">
            <li v-for="path in layer.entry" :key="path"><code>{{ path }}</code></li>
          </ul>
        </li>
      </ol>
    </section>

    <!-- ④ 已实现能力 -->
    <section id="gp-done" class="gp-block">
      <h2 class="gp-block__title">已实现（{{ summary.byStatus.stable }} 项，按模块）</h2>
      <p class="gp-note">
        每一项目前都接着可运行面板，可回到「能力面板」逐项点。点开还能看到对应的 SDK / HTTP 用法与可复现错误。
      </p>
      <div v-for="group in implemented" :key="group.module" class="gp-chips">
        <span class="gp-chips__label">{{ group.module }}</span>
        <span v-for="item in group.items" :key="item.feature" class="gp-chip" :title="item.description.what">
          {{ item.title }}
        </span>
      </div>
    </section>

    <!-- ⑤ 未排期缺口 -->
    <section v-if="guide" id="gp-gap" class="gp-block">
      <h2 class="gp-block__title">未排期缺口（{{ guide.gaps.length }} 项）</h2>
      <p class="gp-note">
        这些是「该做但还没做 / 只做了一半」：按缺口排期。
      </p>
      <ul class="gp-gaps">
        <li v-for="gap in guide.gaps" :key="gap.name" class="gp-gap">
          <div class="gp-gap__head">
            <strong>{{ gap.name }}</strong>
            <span class="gp-gap__state" :class="gap.state === '未开始' ? 'is-todo' : 'is-partial'">
              {{ gap.state }}
            </span>
          </div>
          <p class="gp-gap__line"><span>影响</span>{{ gap.impact }}</p>
          <p class="gp-gap__line"><span>替代</span>{{ gap.alternative }}</p>
        </li>
      </ul>
    </section>

    <!-- ⑦ 源码阅读路径 -->
    <section v-if="guide" id="gp-reading" class="gp-block">
      <h2 class="gp-block__title">源码怎么读：{{ guide.reading.length }} 步</h2>
      <p class="gp-note">
        每一步都配一个「读完能回答的问题」。没有问题牵引的顺序只是文件清单，读完还是不知道边界在哪。
      </p>
      <ol class="gp-steps">
        <li v-for="(step, index) in guide.reading" :key="step.title" class="gp-step">
          <div class="gp-step__head">
            <span class="gp-step__index">{{ index + 1 }}</span>
            <strong>{{ step.title }}</strong>
          </div>
          <p class="gp-step__q">{{ step.question }}</p>
          <p class="gp-step__note">{{ step.note }}</p>
          <ul class="gp-files">
            <li v-for="path in step.paths" :key="path"><code>{{ path }}</code></li>
          </ul>
        </li>
      </ol>
    </section>

    <!-- ⑧ 门禁 -->
    <section v-if="guide" id="gp-gates" class="gp-block">
      <h2 class="gp-block__title">门禁：跑绿了能证明什么</h2>
      <table class="gp-table">
        <thead>
          <tr>
            <th>名称</th>
            <th>命令</th>
            <th>证明什么</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="gate in guide.gates" :key="gate.name">
            <td>{{ gate.name }}</td>
            <td><code>{{ gate.command }}</code></td>
            <td class="gp-why">{{ gate.proves }}</td>
          </tr>
        </tbody>
      </table>
    </section>

    <footer class="gp-foot">
      <p>
        数字来自 <code>features/**/*.yaml</code> 实时聚合，文案与路径来自
        <code>guide/sdk-overview.yaml</code>（<code>{{ guide?.source ?? '未加载' }}</code>）。
        路径是否真实存在由 <code>guide.contract.test.ts</code> 校验——挪了文件却忘了改这一页，测试会先红。
      </p>
    </footer>
  </div>
</template>

<style scoped>
.gp {
  height: 100%;
  overflow: auto;
  padding: 20px 24px 48px;
  scroll-behavior: smooth;
}

/* ---------------------------------------------------------------- 头部 */
.gp-hero {
  border: 1px solid var(--ant-color-border);
  border-radius: var(--wb-radius);
  padding: 18px 20px 14px;
  background: var(--wb-bg-subtle);
}

.gp-title {
  margin: 0 0 6px;
  font-size: 20px;
  font-weight: 600;
}

.gp-tagline {
  margin: 0;
  max-width: 88ch;
  color: var(--ant-color-text-secondary);
}

.gp-kpi {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
  gap: 10px;
  margin: 16px 0 12px;
}

.gp-kpi__item {
  border: 1px solid var(--ant-color-border);
  border-radius: 6px;
  padding: 8px 12px;
  background: var(--wb-bg);
}

.gp-kpi dt {
  font-size: 12px;
  color: var(--ant-color-text-secondary);
}

.gp-kpi dd {
  margin: 2px 0 0;
  font-size: 22px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.gp-kpi dd.is-ok { color: #389e0d; }
.gp-kpi dd.is-muted { color: var(--ant-color-text-secondary); }

.gp-toc {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  border-top: 1px dashed var(--ant-color-border);
  padding-top: 10px;
}

.gp-toc__link {
  height: 24px;
  padding: 0 10px;
  border: 1px solid transparent;
  border-radius: 12px;
  background: var(--ant-color-fill-secondary);
  color: var(--ant-color-text-secondary);
  cursor: pointer;
  font-size: 12px;
}

.gp-toc__link:hover {
  color: var(--ant-color-primary);
  border-color: var(--ant-color-primary);
}

/* ---------------------------------------------------------------- 通用块 */
.gp-alert {
  margin-top: 14px;
  border: 1px solid #ffccc7;
  background: #fff2f0;
  color: #a8071a;
  border-radius: var(--wb-radius);
  padding: 10px 14px;
  font-size: 13px;
}

.gp-alert ul { margin: 6px 0 0; padding-left: 18px; }

.gp-block {
  margin-top: 26px;
  scroll-margin-top: 12px;
}

.gp-block__title {
  margin: 0 0 6px;
  font-size: 15px;
  font-weight: 600;
  padding-left: 8px;
  border-left: 3px solid var(--ant-color-primary);
}

.gp-note {
  margin: 0 0 12px;
  color: var(--ant-color-text-secondary);
  font-size: 13px;
  max-width: 92ch;
}

.gp-note--warn {
  margin-top: -4px;
  padding: 6px 10px;
  border-left: 2px solid var(--ant-color-primary);
  background: var(--ant-color-fill-quaternary);
}

/* ---------------------------------------------------------------- 表格 */
.gp-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}

.gp-table th,
.gp-table td {
  text-align: left;
  padding: 8px 10px;
  border-bottom: 1px solid var(--ant-color-border);
  vertical-align: top;
}

.gp-table th {
  font-weight: 600;
  color: var(--ant-color-text-secondary);
  font-size: 12px;
  background: var(--ant-color-fill-quaternary);
}

.gp-table td.num,
.gp-table th.num {
  text-align: right;
  font-variant-numeric: tabular-nums;
  width: 72px;
}

.gp-table td.gp-why {
  color: var(--ant-color-text-secondary);
  font-size: 12px;
}

.gp-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  /* 收窄：一列全是 100% 时，满宽长条会让表格看起来像标题栏 */
  max-width: 200px;
}

.gp-bar i {
  display: block;
  height: 6px;
  min-width: 2px;
  max-width: 140px;
  border-radius: 3px;
  background: var(--ant-color-primary);
}

.gp-bar span {
  font-size: 12px;
  color: var(--ant-color-text-secondary);
  font-variant-numeric: tabular-nums;
}

/* ---------------------------------------------------------------- 分层 */
.gp-layers {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 10px;
}

.gp-layer {
  border: 1px solid var(--ant-color-border);
  border-radius: var(--wb-radius);
  padding: 12px 14px;
  background: var(--wb-bg);
}

.gp-layer__head {
  display: flex;
  align-items: baseline;
  gap: 8px;
  margin-bottom: 6px;
}

.gp-layer__index {
  font-size: 12px;
  color: var(--ant-color-text-secondary);
  font-variant-numeric: tabular-nums;
}

.gp-layer__name {
  font-size: 14px;
  font-weight: 600;
  color: var(--ant-color-primary);
}

.gp-layer__role {
  margin: 0 0 6px;
  font-size: 13px;
}

.gp-layer__boundary {
  margin: 0 0 8px;
  font-size: 12.5px;
  color: var(--ant-color-text-secondary);
}

.gp-layer__boundary span {
  display: inline-block;
  margin-right: 8px;
  padding: 0 6px;
  border-radius: 4px;
  background: var(--ant-color-fill-secondary);
  font-size: 11px;
}

/* ---------------------------------------------------------------- 文件清单 */
.gp-files {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.gp-files code {
  font-size: 11.5px;
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--ant-color-fill-secondary);
  color: var(--ant-color-text-secondary);
}

/* ---------------------------------------------------------------- 能力 chips */
.gp-chips {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin-bottom: 10px;
}

.gp-chips__label {
  min-width: 92px;
  font-size: 12px;
  color: var(--ant-color-text-secondary);
}

.gp-chip {
  font-size: 12px;
  padding: 2px 8px;
  border-radius: 10px;
  border: 1px solid var(--ant-color-border);
  background: var(--wb-bg);
  cursor: default;
}

/* ---------------------------------------------------------------- 缺口 */
.gp-gaps,
.gp-steps {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 10px;
}

.gp-gap,
.gp-step {
  border: 1px solid var(--ant-color-border);
  border-radius: var(--wb-radius);
  padding: 12px 14px;
  background: var(--wb-bg);
}

.gp-gap__head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}

.gp-gap__state {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--ant-color-fill-secondary);
}

.gp-gap__state.is-todo { color: #d4380d; }
.gp-gap__state.is-partial { color: #d48806; }

.gp-gap__line {
  margin: 0 0 4px;
  font-size: 12.5px;
  color: var(--ant-color-text-secondary);
}

.gp-gap__line span {
  display: inline-block;
  margin-right: 8px;
  padding: 0 6px;
  border-radius: 4px;
  background: var(--ant-color-fill-secondary);
  font-size: 11px;
}

/* ---------------------------------------------------------------- 阅读路径 */
.gp-step__head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}

.gp-step__index {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 20px;
  height: 20px;
  border-radius: 50%;
  background: var(--ant-color-primary);
  color: #fff;
  font-size: 11px;
  font-variant-numeric: tabular-nums;
}

.gp-step__q {
  margin: 0 0 4px;
  font-size: 13px;
  font-weight: 500;
}

.gp-step__note {
  margin: 0 0 8px;
  font-size: 12.5px;
  color: var(--ant-color-text-secondary);
}

/* ---------------------------------------------------------------- 页脚 */
.gp-foot {
  margin-top: 28px;
  padding-top: 12px;
  border-top: 1px solid var(--ant-color-border);
  color: var(--ant-color-text-secondary);
  font-size: 12px;
}

.gp-foot p { margin: 0; max-width: 92ch; }

@media (max-width: 720px) {
  .gp { padding: 14px 14px 40px; }
  .gp-chips__label { min-width: 100%; }
}
</style>
