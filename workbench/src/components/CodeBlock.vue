<script setup lang="ts">
/**
 * 只读代码块（带行号与语法高亮）。
 *
 * 为什么不用 Monaco：试验台展示的都是十几行的用法示例，「看一眼、拷一段」是全部需求，
 * Monaco 的 worker 与体积对它是过剩的。highlight.js 只负责标记与配色，几十 KB 就够，
 * 也让这个工程不依赖任何 IDE 级组件。
 *
 * v-html 的前提：内容是我们自己 manifest 里的文案（构建期内联），且经 highlight.js
 * 或 escapeHtml 转义后才拼进 DOM。
 */
import { computed } from 'vue'
import hljs from 'highlight.js/lib/core'
import bash from 'highlight.js/lib/languages/bash'
import json from 'highlight.js/lib/languages/json'
import python from 'highlight.js/lib/languages/python'
import typescript from 'highlight.js/lib/languages/typescript'

hljs.registerLanguage('bash', bash)
hljs.registerLanguage('json', json)
hljs.registerLanguage('python', python)
hljs.registerLanguage('typescript', typescript)

const props = defineProps<{
  value: string
  language?: string
  path?: string
  readonly?: boolean
}>()

/** 显式 language 优先，否则按 path 后缀猜。 */
function resolveLanguage(): string {
  if (props.language) {
    const key = props.language.toLowerCase()
    if (key === 'shell' || key === 'sh' || key === 'zsh') return 'bash'
    if (key === 'ts') return 'typescript'
    return key
  }
  const ext = (props.path ?? '').split('.').pop()?.toLowerCase() ?? ''
  if (ext === 'py') return 'python'
  if (ext === 'sh') return 'bash'
  if (ext === 'json') return 'json'
  if (ext === 'ts') return 'typescript'
  return ''
}

function escapeHtml(text: string): string {
  return text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}

const highlighted = computed(() => {
  const code = props.value ?? ''
  const language = resolveLanguage()
  const body =
    language && hljs.getLanguage(language)
      ? hljs.highlight(code, { language }).value
      : escapeHtml(code)
  return body
    .split('\n')
    .map((line) => `<span class="code-line">${line || ' '}</span>`)
    .join('')
})
</script>

<template>
  <div class="code-block">
    <pre><code v-html="highlighted"></code></pre>
  </div>
</template>

<style scoped>
.code-block {
  background: var(--ant-color-fill-quaternary);
  border: 1px solid var(--ant-color-border);
  border-radius: 6px;
  overflow: auto;
}

pre {
  margin: 0;
  padding: 8px 0;
  font-size: 12.5px;
  line-height: 1.7;
}

code {
  display: block;
  counter-reset: code-line;
}

/*
 * 必须用 :deep()：``.code-line`` 是 v-html 注入的元素，拿不到 scoped 的 data-v 属性。
 * 写成普通选择器时它**完全不生效**——所有行被当 inline 拼成一行，换行折叠成空格，
 * 而配色是对的（.hljs-* 本来就在 :deep 里），于是很容易被误判成「数据里的换行丢了」。
 */
:deep(.code-line) {
  display: block;
  position: relative;
  padding: 0 12px 0 3.4em;
  white-space: pre;
}

:deep(.code-line::before) {
  counter-increment: code-line;
  content: counter(code-line);
  position: absolute;
  left: 0;
  width: 2.6em;
  text-align: right;
  color: var(--ant-color-text-secondary);
  opacity: 0.45;
  user-select: none;
}

/* 高亮配色：只覆盖用到的几类 token，浅/深自动 */
:deep(.hljs-keyword),
:deep(.hljs-built_in),
:deep(.hljs-literal) { color: #c41d7f; }
:deep(.hljs-string) { color: #389e0d; }
:deep(.hljs-number) { color: #d46b08; }
:deep(.hljs-comment) { color: var(--ant-color-text-secondary); font-style: italic; opacity: 0.8; }
:deep(.hljs-title),
:deep(.hljs-function) { color: #0958d9; }
:deep(.hljs-attr),
:deep(.hljs-attribute) { color: #531dab; }

@media (prefers-color-scheme: dark) {
  :deep(.hljs-keyword),
  :deep(.hljs-built_in),
  :deep(.hljs-literal) { color: #ff85c0; }
  :deep(.hljs-string) { color: #95de64; }
  :deep(.hljs-number) { color: #ffc069; }
  :deep(.hljs-title),
  :deep(.hljs-function) { color: #69b1ff; }
  :deep(.hljs-attr),
  :deep(.hljs-attribute) { color: #b37feb; }
}
</style>
