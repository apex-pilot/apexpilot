<script setup lang="ts">
/**
 * 单次调用面板（form）。
 *
 * 大多数 CRUD 与单次接口都用这个：填输入 → 运行 → 看结果。刻意不做「批量运行」
 * 与「用例集」——那是测试框架的活，试验台只回答「这个接口现在通不通」。
 */
import { computed, ref, watch } from 'vue'
import type { FeatureManifest } from '../types'
import ManifestInputs from './ManifestInputs.vue'
import ResultViewer from './ResultViewer.vue'
import { resolveTester } from './registry'
import { useTesterRun } from './useTesterRun'

const props = defineProps<{ manifest: FeatureManifest }>()

const handler = computed(() => resolveTester(props.manifest.tester.preset))
const { running, events, outcome, run } = useTesterRun()

function initialValues(): Record<string, unknown> {
  const values: Record<string, unknown> = {}
  for (const field of props.manifest.inputs) {
    if (field.example !== undefined && field.example !== null) values[field.name] = field.example
  }
  return values
}

const values = ref<Record<string, unknown>>(initialValues())

// 切换功能时重置输入与结果，避免看到上一个功能的数据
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
  <div class="ft">
    <div v-if="!handler" class="ft-missing">
      该功能声明的测试器 preset <code>{{ manifest.tester.preset }}</code> 未在注册表中实现。
      在 <code>src/workbench/testers/registry.ts</code> 里补上它，面板才会出现运行入口。
    </div>

    <template v-else>
      <div class="ft-head">
        <span class="ft-title">{{ handler.label }}</span>
        <span v-if="!handler.hitsBackend" class="ft-flag">自检 · 不打后端</span>
      </div>

      <ManifestInputs v-model="values" :fields="manifest.inputs" :disabled="running" />

      <div class="ft-actions">
        <button type="button" class="wb-btn wb-btn--primary" :disabled="running" @click="onRun">
          {{ running ? '运行中…' : '运行' }}
        </button>
      </div>

      <ResultViewer :outcome="outcome" :events="events" :running="running" />
    </template>
  </div>
</template>

<style scoped>
.ft {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.ft-missing {
  padding: 12px;
  border-radius: 6px;
  background: #fffbe6;
  border: 1px solid #ffe58f;
  font-size: 12px;
  color: #ad6800;
  line-height: 1.7;
}
.ft-head {
  display: flex;
  align-items: center;
  gap: 10px;
}
.ft-title {
  font-size: 13px;
  font-weight: 600;
}
.ft-flag {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 4px;
  background: #fff7e6;
  color: #d46b08;
}
.ft-actions {
  display: flex;
  gap: 8px;
}
</style>
