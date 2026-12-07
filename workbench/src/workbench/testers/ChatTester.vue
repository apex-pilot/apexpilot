<script setup lang="ts">
/**
 * 对话面板（chat）。
 *
 * 与 form 的差别在于「多轮」：每次发送都把提问追加到消息列表，把回复追加到回答位。
 * 刻意不在这里做会话持久化——试验台刷新即清空，会话存储是业务侧的职责。
 */
import { computed, nextTick, ref, watch } from 'vue'
import type { FeatureManifest } from '../types'
import ResultViewer from './ResultViewer.vue'
import { resolveTester } from './registry'
import { useTesterRun } from './useTesterRun'

const props = defineProps<{ manifest: FeatureManifest }>()

const handler = computed(() => resolveTester(props.manifest.tester.preset))
const { running, events, outcome, run } = useTesterRun()

interface Turn {
  role: 'user' | 'assistant'
  text: string
}

const turns = ref<Turn[]>([])
const draft = ref('')
const listRef = ref<HTMLElement | null>(null)

watch(
  () => props.manifest.feature,
  () => {
    turns.value = []
    draft.value = ''
    events.value = []
    outcome.value = null
  },
)

async function scrollToBottom(): Promise<void> {
  await nextTick()
  if (listRef.value) listRef.value.scrollTop = listRef.value.scrollHeight
}

async function send(): Promise<void> {
  const text = draft.value.trim()
  if (!text || !handler.value || running.value) return

  turns.value = [...turns.value, { role: 'user', text }]
  draft.value = ''
  await scrollToBottom()

  await run(handler.value, { message: text })

  const reply = (outcome.value?.data as { reply?: unknown } | undefined)?.reply
  if (outcome.value?.ok && typeof reply === 'string') {
    turns.value = [...turns.value, { role: 'assistant', text: reply }]
    await scrollToBottom()
  }
}
</script>

<template>
  <div class="ct">
    <div v-if="!handler" class="ct-missing">
      该功能声明的测试器 preset <code>{{ manifest.tester.preset }}</code> 未在注册表中实现。
    </div>

    <template v-else>
      <div class="ct-head">
        <span class="ct-title">{{ handler.label }}</span>
        <span v-if="!handler.hitsBackend" class="ct-flag">自检 · 不打后端</span>
        <span class="ct-count">{{ turns.length }} 条消息</span>
      </div>

      <div ref="listRef" class="ct-list">
        <p v-if="!turns.length" class="ct-empty">还没有对话。输入一句开始。</p>
        <div
          v-for="(turn, index) in turns"
          :key="index"
          class="ct-turn"
          :class="`is-${turn.role}`"
        >
          <span class="ct-role">{{ turn.role === 'user' ? '你' : '助手' }}</span>
          <p class="ct-text">{{ turn.text }}</p>
        </div>
      </div>

      <div class="ct-compose">
        <input
          v-model="draft"
          type="text"
          class="wb-input"
          :disabled="running"
          placeholder="输入提问，回车发送"
          @keyup.enter="send"
        />
        <button
          type="button"
          class="wb-btn wb-btn--primary"
          :disabled="running || !draft.trim()"
          @click="send"
        >
          {{ running ? '生成中…' : '发送' }}
        </button>
      </div>

      <ResultViewer :outcome="outcome" :events="events" :running="running" />
    </template>
  </div>
</template>

<style scoped>
.ct {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.ct-missing {
  padding: 12px;
  border-radius: 6px;
  background: #fffbe6;
  border: 1px solid #ffe58f;
  font-size: 12px;
  color: #ad6800;
}
.ct-head {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 13px;
}
.ct-title {
  font-weight: 600;
}
.ct-flag {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 4px;
  background: #fff7e6;
  color: #d46b08;
}
.ct-count {
  margin-left: auto;
  font-size: 12px;
  color: var(--ant-color-text-secondary, #888);
}
.ct-list {
  max-height: 280px;
  overflow: auto;
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 10px;
  border: 1px solid var(--ant-color-border, #eee);
  border-radius: 8px;
  background: var(--ant-color-fill-quaternary, #fafafa);
}
.ct-empty {
  margin: 0;
  font-size: 12px;
  color: var(--ant-color-text-secondary, #999);
}
.ct-turn {
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-width: 82%;
}
.ct-turn.is-user {
  align-self: flex-end;
  align-items: flex-end;
}
.ct-turn.is-assistant {
  align-self: flex-start;
}
.ct-role {
  font-size: 11px;
  color: var(--ant-color-text-secondary, #999);
}
.ct-text {
  margin: 0;
  padding: 8px 12px;
  border-radius: 10px;
  font-size: 13px;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
}
.ct-turn.is-user .ct-text {
  background: var(--ant-color-primary, #1677ff);
  color: #fff;
}
.ct-turn.is-assistant .ct-text {
  background: #fff;
  border: 1px solid var(--ant-color-border, #eee);
}
.ct-compose {
  display: flex;
  gap: 8px;
}
</style>
