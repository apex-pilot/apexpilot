<script setup lang="ts">
/**
 * 流式面板（stream）。
 *
 * 与 form 的区别只有两点：**逐条可见**、**可中止**。这两点决定了它必须把事件流
 * 平铺展示——如果把事件折叠成「最终结果」，就失去验证流式能力的意义了。
 */
import { computed, ref, watch } from 'vue'
import type { FeatureManifest } from '../types'
import ManifestInputs from './ManifestInputs.vue'
import ResultViewer from './ResultViewer.vue'
import { resolveTester } from './registry'
import { useTesterRun } from './useTesterRun'

const props = defineProps<{ manifest: FeatureManifest }>()

const handler = computed(() => resolveTester(props.manifest.tester.preset))
const { running, events, outcome, run, abort } = useTesterRun()

function initialValues(): Record<string, unknown> {
  const values: Record<string, unknown> = {}
  for (const field of props.manifest.inputs) {
    if (field.example !== undefined && field.example !== null) values[field.name] = field.example
  }
  return values
}

const values = ref<Record<string, unknown>>(initialValues())

watch(
  () => props.manifest.feature,
  () => {
    values.value = initialValues()
    events.value = []
    outcome.value = null
  },
)

async function onRun(): Promise<void> {
  if (!handler.value) return
  await run(handler.value, values.value)
}
</script>

<template>
  <div class="st">
    <div v-if="!handler" class="st-missing">
      该功能声明的测试器 preset <code>{{ manifest.tester.preset }}</code> 未在注册表中实现。
    </div>

    <template v-else>
      <div class="st-head">
        <span class="st-title">{{ handler.label }}</span>
        <span v-if="!handler.hitsBackend" class="st-flag">自检 · 不打后端</span>
        <span class="st-count">已推送 {{ events.length }} 条</span>
      </div>

      <ManifestInputs v-model="values" :fields="manifest.inputs" :disabled="running" />

      <div class="st-actions">
        <button type="button" class="wb-btn wb-btn--primary" :disabled="running" @click="onRun">
          {{ running ? '运行中…' : '开始' }}
        </button>
        <button type="button" class="wb-btn wb-btn--danger" :disabled="!running" @click="abort">
          中止
        </button>
      </div>

      <ResultViewer :outcome="outcome" :events="events" :running="running" />
    </template>
  </div>
</template>

<style scoped>
.st {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.st-missing {
  padding: 12px;
  border-radius: 6px;
  background: #fffbe6;
  border: 1px solid #ffe58f;
  font-size: 12px;
  color: #ad6800;
}
.st-head {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 13px;
}
.st-title {
  font-weight: 600;
}
.st-flag {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 4px;
  background: #fff7e6;
  color: #d46b08;
}
.st-count {
  margin-left: auto;
  font-size: 12px;
  color: var(--ant-color-text-secondary, #888);
}
.st-actions {
  display: flex;
  gap: 8px;
}
</style>
