<script setup lang="ts">
/**
 * 按 manifest 的 inputs 渲染输入控件。
 *
 * 控件由 `type` 字符串推断，不额外加一套字段类型系统 —— manifest 里的 type 是写给人
 * 和模型看的（`integer` / `enum(completed|failed)` / `array<TaskItem>`），
 * 面板只需要从中认出「数字 / 布尔 / 枚举 / 文本」四种编辑形态即可。
 */
import { computed } from 'vue'
import type { FeatureField } from '../types'

const props = defineProps<{
  fields: FeatureField[]
  modelValue: Record<string, unknown>
  disabled?: boolean
}>()

const emit = defineEmits<{ (e: 'update:modelValue', v: Record<string, unknown>): void }>()

type Control = 'number' | 'boolean' | 'enum' | 'text' | 'textarea'

function controlOf(type: string): Control {
  const t = (type || '').toLowerCase()
  if (t.startsWith('integer') || t.startsWith('number') || t === 'int' || t === 'float') return 'number'
  if (t.startsWith('boolean') || t === 'bool') return 'boolean'
  if (t.startsWith('enum')) return 'enum'
  // 长文本用 textarea：粘贴一整篇文档进单行 input 是没法用的
  if (t === 'text' || t.includes('long') || t.includes('multiline')) return 'textarea'
  return 'text'
}

function enumOptions(type: string): string[] {
  const matched = (type || '').match(/enum\(([^)]*)\)/)
  if (!matched) return []
  return matched[1]
    .split('|')
    .map((item) => item.trim())
    .filter(Boolean)
}

function setValue(name: string, value: unknown): void {
  emit('update:modelValue', { ...props.modelValue, [name]: value })
}

/* 原生控件回写：数字框空串要变成 undefined，否则后端会收到 NaN */
function onNumberInput(name: string, event: Event): void {
  const raw = (event.target as HTMLInputElement).value
  setValue(name, raw === '' ? undefined : Number(raw))
}

function onTextInput(name: string, event: Event): void {
  setValue(name, (event.target as HTMLInputElement | HTMLSelectElement).value)
}

function onBoolChange(name: string, event: Event): void {
  setValue(name, (event.target as HTMLInputElement).checked)
}

const hints = computed(() =>
  props.fields.map((field) => ({
    ...field,
    control: controlOf(field.type),
    options: enumOptions(field.type),
  })),
)
</script>

<template>
  <div class="mi">
    <div v-for="field in hints" :key="field.name" class="mi-row">
      <label class="mi-label" :for="`mi-${field.name}`">
        {{ field.name }}
        <span v-if="field.required" class="mi-req">*</span>
        <code class="mi-type">{{ field.type }}</code>
      </label>

      <input
        v-if="field.control === 'number'"
        :id="`mi-${field.name}`"
        type="number"
        class="wb-input"
        :value="modelValue[field.name] as number | undefined"
        :disabled="disabled"
        @input="onNumberInput(field.name, $event)"
      />
      <label v-else-if="field.control === 'boolean'" class="mi-switch">
        <input
          :id="`mi-${field.name}`"
          type="checkbox"
          :checked="Boolean(modelValue[field.name])"
          :disabled="disabled"
          @change="onBoolChange(field.name, $event)"
        />
        <span>{{ Boolean(modelValue[field.name]) ? '是' : '否' }}</span>
      </label>
      <select
        v-else-if="field.control === 'enum'"
        :id="`mi-${field.name}`"
        class="wb-input"
        :value="modelValue[field.name] as string | undefined"
        :disabled="disabled"
        @change="onTextInput(field.name, $event)"
      >
        <option value="">（不指定）</option>
        <option v-for="option in field.options" :key="option" :value="option">{{ option }}</option>
      </select>
      <textarea
        v-else-if="controlOf(field.type) === 'textarea'"
        :id="`mi-${field.name}`"
        class="wb-input wb-textarea"
        rows="8"
        :value="modelValue[field.name] as string | undefined"
        :disabled="disabled"
        :placeholder="field.description || ''"
        @input="onTextInput(field.name, $event)"
      />
      <input
        v-else
        :id="`mi-${field.name}`"
        type="text"
        class="wb-input"
        :value="modelValue[field.name] as string | undefined"
        :disabled="disabled"
        :placeholder="field.description || ''"
        @input="onTextInput(field.name, $event)"
      />

      <p v-if="field.description" class="mi-desc">{{ field.description }}</p>
    </div>

    <p v-if="!fields.length" class="mi-empty">该功能无需输入参数，直接运行即可。</p>
  </div>
</template>

<style scoped>
.wb-textarea {
  font-family: inherit;
  line-height: 1.6;
  resize: vertical;
}

.mi {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.mi-row {
  display: grid;
  grid-template-columns: minmax(140px, 200px) minmax(0, 1fr);
  gap: 10px 14px;
  align-items: center;
}
.mi-label {
  font-size: 13px;
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.mi-req {
  color: #cf1322;
}
.mi-type {
  font-size: 11px;
  padding: 1px 5px;
  border-radius: 4px;
  background: var(--ant-color-fill-secondary, #f5f5f5);
  color: var(--ant-color-text-secondary, #777);
}
.mi-control {
  width: 100%;
}
.mi-switch {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  cursor: pointer;
}
.mi-switch input {
  width: 16px;
  height: 16px;
  accent-color: var(--ant-color-primary);
}
.mi-desc {
  grid-column: 2;
  margin: 0;
  font-size: 12px;
  color: var(--ant-color-text-secondary, #888);
}
.mi-empty {
  margin: 0;
  font-size: 12px;
  color: var(--ant-color-text-secondary, #888);
}
</style>
