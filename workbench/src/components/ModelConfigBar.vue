<script setup lang="ts">
/**
 * 模型配置条：使用方案页顶部的常驻一条。
 *
 * 为什么默认折叠：它不该抢走方案本身的注意力。但状态必须一直可见——「现在跑的
 * 到底是脚本还是你的模型」是读这一页的前提，藏起来等于让人猜。
 *
 * 为什么预设只填 base_url/model 不填 key：key 只能用户自己给。预设给的是
 * 「你大概想连哪儿」，不是「我们已经替你连上了」。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import { modelApi, type ModelConfigState } from '@/api/model'
import { ensureModelConfig, loadStored, saveStored } from '@/utils/modelConfig'

const PRESETS = [
  {
    label: 'DeepSeek',
    kind: 'openai-compat',
    vendor: 'deepseek',
    model: 'deepseek-chat',
    base_url: 'https://api.deepseek.com',
  },
  {
    label: 'OpenAI',
    kind: 'openai-compat',
    vendor: 'openai',
    model: 'gpt-4o-mini',
    base_url: 'https://api.openai.com/v1',
  },
  {
    label: 'Ollama 本地',
    kind: 'openai-compat',
    vendor: 'ollama',
    model: 'qwen2.5',
    base_url: 'http://localhost:11434/v1',
  },
  {
    label: 'Anthropic',
    kind: 'anthropic',
    vendor: 'anthropic',
    model: 'claude-3-5-sonnet-latest',
    base_url: 'https://api.anthropic.com',
  },
] as const

const form = reactive({
  kind: 'openai-compat' as 'openai-compat' | 'anthropic',
  vendor: 'deepseek',
  model: 'deepseek-chat',
  base_url: 'https://api.deepseek.com',
  api_key: '',
  timeout: 30,
  max_tokens: 4096,
})

const state = ref<ModelConfigState | null>(null)
const open = ref(false)
const busy = ref(false)
const message = ref('')

const isReal = computed(() => state.value?.provider?.startsWith('real:') ?? false)

const statusText = computed(() => {
  if (!state.value) return '未知（demo_server 没起？）'
  return isReal.value ? state.value.provider : '脚本 provider（未配置模型）'
})

function applyPreset(p: (typeof PRESETS)[number]): void {
  form.kind = p.kind
  form.vendor = p.vendor
  form.model = p.model
  form.base_url = p.base_url
}

onMounted(async () => {
  const stored = loadStored()
  if (stored) Object.assign(form, stored)
  // 先把本地缓存重下发给服务端（它可能刚重启过），再读真实状态
  state.value = await ensureModelConfig()
})

async function save(): Promise<void> {
  if (busy.value) return
  busy.value = true
  message.value = ''
  try {
    const result = await modelApi.setConfig({ ...form })
    state.value = result
    saveStored({ ...form })
    message.value = `已生效（key ${result.key_hint ?? '***'}）`
    open.value = false
  } catch (cause) {
    message.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    busy.value = false
  }
}

async function clear(): Promise<void> {
  if (busy.value) return
  busy.value = true
  message.value = ''
  try {
    const result = await modelApi.clearConfig()
    saveStored(null)
    form.api_key = ''
    state.value = { configured: false, provider: result.provider, note: result.note }
    message.value = result.note
  } catch (cause) {
    message.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <section class="mc" :class="{ 'is-real': isReal }">
    <div class="mc-head">
      <span class="mc-dot" aria-hidden="true"></span>
      <span class="mc-label">模型</span>
      <code class="mc-status" :title="state?.note">{{ statusText }}</code>
      <button type="button" class="mc-toggle" @click="open = !open">
        {{ open ? '收起' : '配置' }}
      </button>
    </div>

    <div v-if="open" class="mc-body">
      <div class="mc-presets">
        <button
          v-for="p in PRESETS"
          :key="p.label"
          type="button"
          class="mc-preset"
          @click="applyPreset(p)"
        >
          {{ p.label }}
        </button>
      </div>

      <div class="mc-grid">
        <label class="mc-field">
          <span>协议</span>
          <select v-model="form.kind">
            <option value="openai-compat">OpenAI 兼容（/chat/completions）</option>
            <option value="anthropic">Anthropic（/v1/messages）</option>
          </select>
        </label>
        <label class="mc-field">
          <span>vendor</span>
          <input v-model="form.vendor" placeholder="deepseek / openai / ollama" />
        </label>
        <label class="mc-field mc-field--wide">
          <span>base_url</span>
          <input v-model="form.base_url" placeholder="https://api.deepseek.com" />
        </label>
        <label class="mc-field">
          <span>model</span>
          <input v-model="form.model" placeholder="deepseek-chat" />
        </label>
        <label class="mc-field mc-field--wide">
          <span>api_key</span>
          <input
            v-model="form.api_key"
            type="password"
            autocomplete="off"
            placeholder="只存本机，只发给 localhost"
          />
        </label>
        <label class="mc-field">
          <span>timeout（秒）</span>
          <input v-model.number="form.timeout" type="number" min="0.5" max="300" step="0.5" />
        </label>
        <label v-if="form.kind === 'anthropic'" class="mc-field">
          <span>max_tokens</span>
          <input v-model.number="form.max_tokens" type="number" min="1" />
        </label>
      </div>

      <div class="mc-actions">
        <button type="button" class="mc-btn mc-btn--primary" :disabled="busy" @click="save">
          {{ busy ? '下发中…' : '保存并生效' }}
        </button>
        <button type="button" class="mc-btn" :disabled="busy" @click="clear">清除</button>
        <span v-if="message" class="mc-msg">{{ message }}</span>
      </div>

      <p class="mc-warn">
        api_key 只存本机 localStorage、只发给本地 demo_server，不落盘、不进日志、不回显完整值。
        demo_server 一旦暴露到公网，任何人都能改这个配置并消耗你的额度 —— 别那么用。
      </p>
    </div>
  </section>
</template>

<style scoped>
.mc {
  border: 1px solid var(--ant-color-border, #eee);
  border-radius: 8px;
  background: var(--ant-color-fill-quaternary, #fafafa);
  padding: 8px 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.mc.is-real {
  border-color: var(--ant-color-success-border, #b7eb8f);
  background: var(--ant-color-success-bg, #f6ffed);
}
.mc-head {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
}
.mc-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--ant-color-text-tertiary, #bbb);
  flex: none;
}
.mc.is-real .mc-dot {
  background: var(--ant-color-success, #52c41a);
}
.mc-label {
  color: var(--ant-color-text-secondary, #666);
  flex: none;
}
.mc-status {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  color: var(--ant-color-text);
  flex: 1;
  min-width: 0;
  overflow-wrap: anywhere;
}
.mc-toggle {
  flex: none;
  padding: 2px 10px;
  font-size: 11px;
  border-radius: 999px;
  border: 1px solid var(--ant-color-border, #d9d9d9);
  background: var(--wb-bg, #fff);
  color: var(--ant-color-text);
  cursor: pointer;
}
.mc-toggle:hover {
  border-color: var(--ant-color-primary, #1677ff);
  color: var(--ant-color-primary, #1677ff);
}
.mc-body {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding-top: 8px;
  border-top: 1px dashed var(--ant-color-border, #eee);
}
.mc-presets {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.mc-preset {
  padding: 3px 10px;
  font-size: 11px;
  border-radius: 999px;
  border: 1px solid var(--ant-color-border, #d9d9d9);
  background: var(--wb-bg, #fff);
  color: var(--ant-color-text);
  cursor: pointer;
}
.mc-preset:hover {
  border-color: var(--ant-color-primary, #1677ff);
  color: var(--ant-color-primary, #1677ff);
}
.mc-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 6px 8px;
}
.mc-field {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 11px;
  color: var(--ant-color-text-secondary, #888);
  min-width: 0;
}
.mc-field--wide {
  grid-column: span 2;
}
.mc-field input,
.mc-field select {
  width: 100%;
  min-width: 0;
  padding: 4px 7px;
  font-size: 12px;
  border-radius: 5px;
  border: 1px solid var(--ant-color-border, #ddd);
  background: var(--wb-bg, #fff);
  color: var(--ant-color-text);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}
.mc-field input:focus,
.mc-field select:focus {
  outline: none;
  border-color: var(--ant-color-primary, #1677ff);
}
.mc-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.mc-btn {
  padding: 4px 12px;
  font-size: 12px;
  border-radius: 6px;
  border: 1px solid var(--ant-color-border, #ddd);
  background: var(--wb-bg, #fff);
  color: var(--ant-color-text);
  cursor: pointer;
}
.mc-btn--primary {
  background: var(--ant-color-primary, #1677ff);
  border-color: var(--ant-color-primary, #1677ff);
  color: #fff;
}
.mc-btn:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}
.mc-msg {
  font-size: 11px;
  color: var(--ant-color-text-secondary, #666);
  overflow-wrap: anywhere;
}
.mc-warn {
  margin: 0;
  font-size: 11px;
  line-height: 1.6;
  color: var(--ant-color-warning-text, #ad6800);
}
</style>
