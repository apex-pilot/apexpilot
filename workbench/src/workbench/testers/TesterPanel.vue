<script setup lang="ts">
/**
 * 测试面板分发：按 manifest 的 tester.type 选一个面板。
 *
 * 能加新类的标准不是「数量」，而是**它能不能是数据驱动的统一面板**：
 * 形状由 manifest 字段决定、不给单个功能定制，就加；否则宁可先用 raw 顶着。
 *
 * - form / stream / chat：调后端，形状由 inputs + preset 决定
 * - cli：命令在终端执行，形状由 commands 决定
 * - raw：兜底，明确表示「还没有面板」
 */
import { computed } from 'vue'
import type { FeatureManifest } from '../types'
import ChatTester from './ChatTester.vue'
import CliTester from './CliTester.vue'
import FormTester from './FormTester.vue'
import StreamTester from './StreamTester.vue'

const props = defineProps<{ manifest: FeatureManifest }>()

const panel = computed(() => {
  switch (props.manifest.tester.type) {
    case 'form':
      return FormTester
    case 'stream':
      return StreamTester
    case 'chat':
      return ChatTester
    case 'cli':
      return CliTester
    default:
      return null
  }
})
</script>

<template>
  <component :is="panel" v-if="panel" :manifest="manifest" />
  <div v-else class="tp-raw">
    <p class="tp-raw__title">该功能暂无可运行面板</p>
    <p class="tp-raw__desc">
      它声明的 <code>tester.type</code> 是 <code>{{ manifest.tester.type }}</code>。
      需要现场验证时，请按下方「用法」里的示例手动调用；
      接入面板的步骤：在 <code>registry.ts</code> 增加 preset 并把 <code>tester.type</code>
      改成 form / stream / chat，命令类功能则改成 cli 并补上 <code>tester.commands</code>。
    </p>
  </div>
</template>

<style scoped>
.tp-raw {
  padding: 14px;
  border: 1px dashed var(--ant-color-border, #ddd);
  border-radius: 8px;
  background: var(--ant-color-fill-quaternary, #fafafa);
}
.tp-raw__title {
  margin: 0 0 6px;
  font-size: 13px;
  font-weight: 600;
}
.tp-raw__desc {
  margin: 0;
  font-size: 12px;
  line-height: 1.8;
  color: var(--ant-color-text-secondary, #777);
}
</style>
