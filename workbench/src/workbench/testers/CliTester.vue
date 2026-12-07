<script setup lang="ts">
/**
 * 命令行面板：列出命令、一键复制，并说清「在终端执行，不是在这里点」。
 *
 * 为什么值得单开一类：CLI 没有 HTTP 入口，若判成 raw，它就永远标不了 stable ——
 * 要么撒谎标 planned，要么给 CLI 硬造一个假接口。而「能复制到正确命令」本身
 * 就是可验证的体验，面板完全由 manifest 的 commands 驱动，不是给单个功能定制。
 */
import { computed, ref } from 'vue'
import type { FeatureManifest } from '../types'

const props = defineProps<{ manifest: FeatureManifest }>()

const commands = computed(() => props.manifest.tester.commands ?? [])
const copiedIndex = ref<number | null>(null)
const failedIndex = ref<number | null>(null)

async function copyAt(index: number, text: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(text)
    copiedIndex.value = index
    failedIndex.value = null
    window.setTimeout(() => {
      if (copiedIndex.value === index) copiedIndex.value = null
    }, 1500)
  } catch {
    // 非 HTTPS 或用户拒绝授权时 clipboard 不可用：不静默失败，告诉用户手动选中
    failedIndex.value = index
  }
}
</script>

<template>
  <div class="cli-tester">
    <p class="cli-tester__hint">
      下列命令在终端里执行 —— 面板只负责给你正确的命令，不会替你跑。
      <code>apex</code> 由 <code>pip install apexpilot-framework</code> 提供。
    </p>

    <ul class="cli-tester__list">
      <li v-for="(command, index) in commands" :key="index" class="cli-tester__item">
        <code class="cli-tester__cmd">{{ command }}</code>
        <button
          type="button"
          class="wb-btn wb-btn--sm"
          @click="copyAt(index, command)"
        >
          {{ copiedIndex === index ? '已复制' : '复制' }}
        </button>
      </li>
    </ul>

    <p v-if="failedIndex !== null" class="cli-tester__fail">
      浏览器拒绝了剪贴板写入（非 HTTPS 环境常见），请手动选中命令复制。
    </p>
  </div>
</template>

<style scoped>
.cli-tester__hint {
  margin: 0 0 10px;
  font-size: 12px;
  line-height: 1.8;
  color: var(--ant-color-text-secondary, #777);
}

.cli-tester__list {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.cli-tester__item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 10px;
  border: 1px solid var(--ant-color-border, #ddd);
  border-radius: 6px;
  background: var(--ant-color-fill-quaternary, #fafafa);
}

.cli-tester__cmd {
  flex: 1;
  min-width: 0;
  font-size: 12.5px;
  white-space: pre-wrap;
  word-break: break-all;
}

.cli-tester__fail {
  margin: 8px 0 0;
  font-size: 12px;
  color: #cf1322;
}
</style>
