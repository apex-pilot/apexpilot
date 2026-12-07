<script setup lang="ts">
/**
 * 结果展示：状态条 + 事件时间轴 + 结果 JSON。
 *
 * 刻意把「耗时」和「错误码」放在最显眼处：验证一个接口时，先看通不通、多快、
 * 报什么错，最后才关心正文长什么样。正文收在折叠里，避免大响应淹没关键信息。
 */
import { computed } from 'vue'
import CodeBlock from '@/components/CodeBlock.vue'
import type { TesterEvent, TesterOutcome } from './registry'

const props = defineProps<{
  outcome: TesterOutcome | null
  events: TesterEvent[]
  running: boolean
}>()

const statusText = computed(() => {
  if (props.running) return '运行中'
  if (!props.outcome) return '未运行'
  return props.outcome.ok ? '成功' : '失败'
})

const statusClass = computed(() => {
  if (props.running) return 'is-running'
  if (!props.outcome) return 'is-idle'
  return props.outcome.ok ? 'is-ok' : 'is-fail'
})

const resultJson = computed(() => {
  const payload = props.outcome?.data ?? props.outcome?.error ?? null
  if (payload === null) return ''
  if (typeof payload === 'string') return payload
  try {
    return JSON.stringify(payload, null, 2)
  } catch {
    return String(payload)
  }
})

function formatClock(at: number): string {
  const date = new Date(at)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}.${String(
    date.getMilliseconds(),
  ).padStart(3, '0')}`
}
</script>

<template>
  <section class="rv">
    <header class="rv-head">
      <span class="rv-status" :class="statusClass">{{ statusText }}</span>
      <span v-if="outcome" class="rv-meta">耗时 {{ Math.round(outcome.durationMs) }} ms</span>
      <span v-if="outcome?.errorCode" class="rv-code">{{ outcome.errorCode }}</span>
      <span v-if="outcome && !outcome.ok && !outcome.errorCode" class="rv-code">无错误码</span>
    </header>

    <p v-if="outcome && !outcome.ok" class="rv-error">{{ outcome.error }}</p>

    <ol v-if="events.length" class="rv-events">
      <li v-for="(event, index) in events" :key="`${event.at}-${index}`" class="rv-event">
        <span class="rv-event__time">{{ formatClock(event.at) }}</span>
        <span class="rv-event__label">{{ event.label }}</span>
        <span v-if="event.detail" class="rv-event__detail">{{ event.detail }}</span>
      </li>
    </ol>

    <details v-if="resultJson" class="rv-result" open>
      <summary>结果（{{ outcome?.ok ? '返回体' : '错误详情' }}）</summary>
      <div class="rv-result__body">
        <CodeBlock :value="resultJson" language="json" read-only />
      </div>
    </details>
  </section>
</template>

<style scoped>
.rv {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.rv-head {
  display: flex;
  align-items: center;
  gap: 12px;
  font-size: 12px;
}
.rv-status {
  padding: 2px 8px;
  border-radius: 999px;
  font-weight: 600;
}
.rv-status.is-idle {
  background: var(--ant-color-fill-secondary, #f0f0f0);
  color: var(--ant-color-text-secondary, #666);
}
.rv-status.is-running {
  background: #e6f4ff;
  color: #0958d9;
}
.rv-status.is-ok {
  background: #f6ffed;
  color: #389e0d;
}
.rv-status.is-fail {
  background: #fff2f0;
  color: #cf1322;
}
.rv-meta {
  color: var(--ant-color-text-secondary, #888);
}
.rv-code {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  color: #cf1322;
}
.rv-error {
  margin: 0;
  padding: 8px 10px;
  border-radius: 6px;
  background: #fff2f0;
  color: #a8071a;
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-word;
}
.rv-events {
  margin: 0;
  padding: 0;
  list-style: none;
  max-height: 220px;
  overflow: auto;
  border-left: 2px solid var(--ant-color-border, #eee);
}
.rv-event {
  display: flex;
  gap: 10px;
  padding: 4px 10px;
  font-size: 12px;
  position: relative;
}
.rv-event::before {
  content: '';
  position: absolute;
  left: -5px;
  top: 10px;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--ant-color-primary, #1677ff);
}
.rv-event__time {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  color: var(--ant-color-text-secondary, #999);
  flex: none;
}
.rv-event__label {
  font-weight: 500;
  flex: none;
}
.rv-event__detail {
  color: var(--ant-color-text-secondary, #777);
  word-break: break-all;
}
.rv-result summary {
  cursor: pointer;
  font-size: 12px;
  color: var(--ant-color-text-secondary, #666);
}
/*
 * 结果体**不锁高度、不隐藏溢出**——与 ``FeatureDetail`` 的 ``.fd-code`` 同一条规矩。
 *
 * 之前是 ``height: 220px`` + ``overflow: hidden``：返回体一旦比 220px 长，
 * ``CodeBlock`` 自己的 ``overflow: auto`` 根本不会触发（它的高度跟着内容长，
 * 永远不产生自身溢出），多出来的部分被这层直接裁掉——既看不见，也滚不到，
 * 于是「结果（返回体）」里永远只看得到前十几行。但看返回体的全部目的就是读全。
 *
 * 边框也去掉：``CodeBlock`` 自己已经有一层，这里再套一层是双线框。
 * 内容再长由外层 ``.wb-detail`` 滚动；不想看就点上面的折叠标题收起来。
 */
.rv-result__body {
  margin-top: 6px;
  min-width: 0;
}
</style>
