<script setup lang="ts">
/**
 * 功能详情：四件套的展示面。
 *
 * 四个区块的顺序是**故意的**：先讲清楚这是什么（说明），再给可直接复制的调用方式
 * （用法），然后才是能点的面板（测试），最后是它调了哪个 api 模块（接口）。
 * 反过来先给面板，读者只会瞎点，不知道自己在验证什么。
 */
import { computed, ref } from 'vue'
import CodeBlock from '@/components/CodeBlock.vue'
import FeatureStatusBadge from '@/components/StatusBadge.vue'
import TesterPanel from './testers/TesterPanel.vue'
import { resolveTester } from './testers/registry'
import {
  MANIFEST_STATUS_LABELS,
  MANIFEST_TO_FEATURE_STATUS,
  type FeatureManifest,
} from './types'

const props = defineProps<{ manifest: FeatureManifest }>()

type UsageTab = 'sdk' | 'http'
const usageTab = ref<UsageTab>('sdk')
const copied = ref<UsageTab | null>(null)

const handler = computed(() => resolveTester(props.manifest.tester.preset))
const usageText = computed(() => props.manifest.usage[usageTab.value])

async function copyUsage(): Promise<void> {
  try {
    await navigator.clipboard.writeText(usageText.value)
    copied.value = usageTab.value
    window.setTimeout(() => {
      if (copied.value === usageTab.value) copied.value = null
    }, 1600)
  } catch {
    // 剪贴板不可用（非安全上下文）时不要静默失败：让用户能手动选中
    copied.value = null
  }
}
</script>

<template>
  <article class="fd">
    <header class="fd-head">
      <div class="fd-head__main">
        <h2 class="fd-title">{{ manifest.title }}</h2>
        <code class="fd-id">{{ manifest.feature }}</code>
        <FeatureStatusBadge :status="MANIFEST_TO_FEATURE_STATUS[manifest.status]" />
        <span class="fd-status">{{ MANIFEST_STATUS_LABELS[manifest.status] }}</span>
      </div>
      <div class="fd-head__meta">
        <span>模块 <strong>{{ manifest.module }}</strong></span>
        <span class="fd-src">{{ manifest.source }}</span>
      </div>
    </header>

    <!-- ① 功能说明 -->
    <section class="fd-block">
      <h3 class="fd-block__title">功能说明</h3>
      <dl class="fd-desc">
        <dt>是什么</dt>
        <dd>{{ manifest.description.what }}</dd>
        <dt>解决什么</dt>
        <dd>{{ manifest.description.why }}</dd>
        <dt class="fd-not">不做</dt>
        <dd class="fd-not">{{ manifest.description.notDoing }}</dd>
      </dl>
      <p v-if="manifest.related.length" class="fd-related">
        相关：<code v-for="rel in manifest.related" :key="rel" class="fd-related__item">{{ rel }}</code>
      </p>
    </section>

    <!-- ② 使用方式 -->
    <section class="fd-block">
      <div class="fd-block__bar">
        <h3 class="fd-block__title">使用方式</h3>
        <div class="fd-seg" role="tablist">
          <button
            v-for="tab in (['sdk', 'http'] as UsageTab[])"
            :key="tab"
            type="button"
            role="tab"
            :aria-selected="usageTab === tab"
            class="fd-seg__btn"
            :class="{ 'is-on': usageTab === tab }"
            @click="usageTab = tab"
          >
            {{ tab === 'sdk' ? 'SDK' : 'HTTP' }}
          </button>
        </div>
        <button type="button" class="wb-btn wb-btn--sm" @click="copyUsage">
          {{ copied === usageTab ? '已复制' : '复制' }}
        </button>
      </div>
      <div class="fd-code">
        <CodeBlock :value="usageText" :language="usageTab === 'sdk' ? 'python' : 'shell'" read-only />
      </div>
    </section>

    <!-- ③ 前端测试模块 -->
    <section class="fd-block">
      <h3 class="fd-block__title">测试面板</h3>
      <TesterPanel :manifest="manifest" />
    </section>

    <!-- ④ 接口模块 -->
    <section class="fd-block">
      <h3 class="fd-block__title">接口模块</h3>
      <p class="fd-api">
        <template v-if="handler">
          面板真实调用：<code>{{ handler.apiModule }}</code>
        </template>
        <template v-else-if="manifest.tester.type === 'cli'">
          命令在终端执行，<strong>不经 api 层</strong>（设计如此，无需 preset）。
          上面的命令就是它唯一的入口。
        </template>
        <template v-else>
          尚未接入 api 层（preset <code>{{ manifest.tester.preset }}</code>）。
        </template>
      </p>

      <div class="fd-tables">
        <div>
          <h4 class="fd-sub">输入</h4>
          <table class="fd-table">
            <thead>
              <tr><th>字段</th><th>类型</th><th>必填</th><th>说明</th></tr>
            </thead>
            <tbody>
              <tr v-for="field in manifest.inputs" :key="field.name">
                <td><code>{{ field.name }}</code></td>
                <td>{{ field.type }}</td>
                <td>{{ field.required ? '是' : '否' }}</td>
                <td>{{ field.description || '—' }}</td>
              </tr>
              <tr v-if="!manifest.inputs.length">
                <td colspan="4" class="fd-empty">无输入参数</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div>
          <h4 class="fd-sub">输出</h4>
          <table class="fd-table">
            <thead>
              <tr><th>字段</th><th>类型</th><th>说明</th></tr>
            </thead>
            <tbody>
              <tr v-for="field in manifest.outputs" :key="field.name">
                <td><code>{{ field.name }}</code></td>
                <td>{{ field.type }}</td>
                <td>{{ field.description || '—' }}</td>
              </tr>
              <tr v-if="!manifest.outputs.length">
                <td colspan="3" class="fd-empty">无输出声明</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <h4 class="fd-sub">错误</h4>
      <ul class="fd-errors">
        <li v-for="err in manifest.errors" :key="err.code" class="fd-error">
          <code class="fd-error__code">{{ err.code }}</code>
          <span class="fd-error__msg">{{ err.message }}</span>
          <span class="fd-error__trigger">复现：{{ err.trigger }}</span>
        </li>
      </ul>
    </section>
  </article>
</template>

<style scoped>
.fd {
  display: flex;
  flex-direction: column;
  gap: 18px;
}
.fd-head {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--ant-color-border, #f0f0f0);
}
.fd-head__main {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.fd-title {
  margin: 0;
  font-size: 18px;
  font-weight: 600;
}
.fd-id {
  font-size: 12px;
  padding: 2px 6px;
  border-radius: 4px;
  background: var(--ant-color-fill-secondary, #f5f5f5);
  color: var(--ant-color-text-secondary, #666);
}
.fd-status {
  font-size: 12px;
  color: var(--ant-color-text-secondary, #888);
}
.fd-head__meta {
  display: flex;
  gap: 14px;
  font-size: 12px;
  color: var(--ant-color-text-secondary, #888);
}
.fd-src {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}
.fd-block {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.fd-block__bar {
  display: flex;
  align-items: center;
  gap: 12px;
}
.fd-block__title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
}
.fd-block__bar .fd-block__title {
  margin-right: auto;
}
.fd-desc {
  margin: 0;
  display: grid;
  grid-template-columns: 72px minmax(0, 1fr);
  gap: 8px 12px;
  font-size: 13px;
  line-height: 1.7;
}
.fd-desc dt {
  color: var(--ant-color-text-secondary, #888);
}
.fd-desc dd {
  margin: 0;
}
.fd-not {
  color: #ad6800;
}
.fd-related {
  margin: 0;
  font-size: 12px;
  color: var(--ant-color-text-secondary, #888);
}
.fd-related__item {
  margin-right: 8px;
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--ant-color-fill-secondary, #f5f5f5);
}
.fd-seg {
  display: inline-flex;
  padding: 2px;
  border-radius: 6px;
  background: var(--ant-color-fill-secondary, #f5f5f5);
}
.fd-seg__btn {
  border: 0;
  background: transparent;
  padding: 4px 12px;
  border-radius: 4px;
  font-size: 12px;
  cursor: pointer;
  color: var(--ant-color-text-secondary, #666);
}
.fd-seg__btn.is-on {
  background: #fff;
  color: var(--ant-color-text, #222);
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.08);
}
/*
 * 用法示例容器**不锁高度、不隐藏溢出**。
 *
 * 之前是 ``height: 180px`` + ``overflow: hidden``：30 行的示例只露出前 8 行，
 * 剩下的既看不见也滚不到——而用法示例的全部价值就是「能读全、能对照着拷」。
 * 版面整齐不值得用这个换。
 *
 * 边框也去掉：``CodeBlock`` 自己已经有一层，这里再套一层会出现双线框。
 */
.fd-code {
  min-width: 0;
}
.fd-api {
  margin: 0;
  font-size: 12px;
  color: var(--ant-color-text-secondary, #666);
}
.fd-tables {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
  gap: 16px;
}
.fd-sub {
  margin: 4px 0 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--ant-color-text-secondary, #666);
}
.fd-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}
.fd-table th,
.fd-table td {
  text-align: left;
  padding: 6px 8px;
  border-bottom: 1px solid var(--ant-color-border, #f0f0f0);
  vertical-align: top;
}
.fd-table th {
  color: var(--ant-color-text-secondary, #888);
  font-weight: 500;
}
.fd-empty {
  text-align: center;
  color: var(--ant-color-text-secondary, #aaa);
}
.fd-errors {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.fd-error {
  display: flex;
  gap: 10px;
  align-items: baseline;
  flex-wrap: wrap;
  font-size: 12px;
  padding: 8px 10px;
  border-radius: 6px;
  background: #fff2f0;
}
.fd-error__code {
  font-weight: 600;
  color: #cf1322;
}
.fd-error__msg {
  color: #a8071a;
}
.fd-error__trigger {
  margin-left: auto;
  color: #ad6800;
}
</style>
