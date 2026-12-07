<script setup lang="ts">
/**
 * 登录页：进入试验台的第一道门。
 *
 * demo 没有账号密码 —— 这里的「登录」就是调 `/auth/dev-token` 换一个本地令牌。
 * 它拦不住任何人（端点本身公开），存在的意义是把「我现在是谁」变成一次**可见的**
 * 步骤：之前 demo 重启换了签名密钥，401 会散落在各个面板里，用户得去
 * 能力面板的 auth 条目里找那个按钮。
 *
 * 三种状态必须分开，混在一起就会给出错误指引：
 *   checking  用本地 token 探一次 whoami
 *   form      没有 token / token 失效 / 主动退出
 *   offline   连不上 demo_server —— 这时显示登录表单只会让人白点
 *
 * 一个实测得来的边界：这个 demo 的 `whoami` 对匿名请求**直接 401**（网关在进入
 * handler 之前就拦了），不会返回 200 + anonymous=true。所以「没有令牌」不必先问，
 * 直接显示表单；只有「带着令牌但失效」才需要清掉旧值并说明原因。
 */
import { onMounted, reactive, ref } from 'vue'
import { ApiError, clearToken, getToken, setToken } from '@/api/client'
import { authApi, type Identity } from '@/api/auth'

const emit = defineEmits<{ authenticated: [Identity] }>()

const SCOPES = [
  { value: 'chat', label: 'chat', hint: '绝大多数端点的基本要求' },
  { value: 'event:subscribe', label: 'event:subscribe', hint: '订阅事件流' },
  { value: 'event:publish', label: 'event:publish', hint: '发布事件（回放、联动要用）' },
] as const

const phase = ref<'checking' | 'form' | 'offline'>('checking')
const busy = ref(false)
const error = ref('')

const form = reactive({
  sub: 'alice',
  scopes: ['chat', 'event:subscribe', 'event:publish'] as string[],
})

function toggleScope(value: string): void {
  const i = form.scopes.indexOf(value)
  if (i >= 0) form.scopes.splice(i, 1)
  else form.scopes.push(value)
}

function describe(cause: unknown): string {
  return cause instanceof Error ? cause.message : String(cause)
}

async function probe(): Promise<void> {
  error.value = ''

  // 没有本地令牌就不用问了：这个 demo 的 whoami 对匿名请求直接 401，
  // 问一次只是多一个请求和一条误导性的「令牌已失效」。
  if (!getToken()) {
    phase.value = 'form'
    return
  }

  phase.value = 'checking'
  try {
    const identity = await authApi.whoami()
    if (identity.anonymous) {
      phase.value = 'form'
      return
    }
    emit('authenticated', identity)
  } catch (cause) {
    if (cause instanceof ApiError && cause.status === 401) {
      // 带着令牌却被拒：说明签名密钥变了（demo 重启）。清掉旧值再让人重签
      clearToken()
      phase.value = 'form'
      error.value = '本地令牌已失效（demo 重启会更换签名密钥），重新签发即可'
      return
    }
    phase.value = 'offline'
    error.value = describe(cause)
  }
}

async function login(): Promise<void> {
  if (busy.value) return
  const sub = form.sub.trim()
  if (!sub) {
    error.value = '主体名不能为空'
    return
  }
  busy.value = true
  error.value = ''
  try {
    const issued = await authApi.issueDevToken({ sub, scopes: form.scopes })
    setToken(issued.access_token)
    const identity = await authApi.whoami()
    if (identity.anonymous) {
      // 签了但服务端仍认为匿名：说明令牌没被接受，不能放行
      error.value = '服务端仍判定为匿名 —— 检查 demo_server 的签名密钥配置'
      return
    }
    emit('authenticated', identity)
  } catch (cause) {
    error.value = describe(cause)
  } finally {
    busy.value = false
  }
}

onMounted(probe)
</script>

<template>
  <div class="gate">
    <div class="gate-card">
      <header class="gate-head">
        <h1 class="gate-title">进入试验台</h1>
        <p class="gate-sub">
          demo 没有账号密码。这里签发的是一个<strong>本地开发令牌</strong>，用来驱动面板上的真实端点。
        </p>
      </header>

      <div v-if="phase === 'checking'" class="gate-state">检查登录态…</div>

      <div v-else-if="phase === 'offline'" class="gate-state gate-state--warn">
        <p class="gate-state__title">连不上 demo_server</p>
        <pre class="gate-cmd">cd sdk/examples
../.venv/bin/python -m demo_server</pre>
        <p class="gate-msg">{{ error }}</p>
        <button type="button" class="gate-btn" @click="probe">重试</button>
      </div>

      <form v-else class="gate-form" @submit.prevent="login">
        <label class="gate-field">
          <span>主体（subject）</span>
          <input v-model="form.sub" autocomplete="off" placeholder="alice" />
        </label>

        <fieldset class="gate-scopes">
          <legend>scope</legend>
          <label v-for="s in SCOPES" :key="s.value" class="gate-scope">
            <input
              type="checkbox"
              :checked="form.scopes.includes(s.value)"
              @change="toggleScope(s.value)"
            />
            <code>{{ s.label }}</code>
            <span class="gate-scope__hint">{{ s.hint }}</span>
          </label>
        </fieldset>

        <p v-if="error" class="gate-msg gate-msg--err">{{ error }}</p>

        <button type="submit" class="gate-btn gate-btn--primary" :disabled="busy">
          {{ busy ? '签发中…' : '签发令牌并进入' }}
        </button>

        <p class="gate-warn">
          令牌只存在本机 localStorage。demo_server 每次重启都会更换签名密钥，届时会回到这一页。
        </p>
      </form>
    </div>
  </div>
</template>

<style scoped>
.gate {
  flex: 1 1 auto;
  min-height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 32px 20px;
  background: var(--wb-bg-subtle, #fafafa);
}
.gate-card {
  width: 100%;
  max-width: 460px;
  display: flex;
  flex-direction: column;
  gap: 16px;
  padding: 24px;
  border-radius: 12px;
  background: var(--wb-bg, #fff);
  border: 1px solid var(--ant-color-border, #eee);
}
.gate-head {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.gate-title {
  margin: 0;
  font-size: 18px;
  font-weight: 600;
  color: var(--ant-color-text);
}
.gate-sub {
  margin: 0;
  font-size: 12px;
  line-height: 1.7;
  color: var(--ant-color-text-secondary, #666);
}
.gate-state {
  font-size: 13px;
  color: var(--ant-color-text-secondary, #666);
}
.gate-state--warn {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px;
  border-radius: 8px;
  background: var(--ant-color-warning-bg, #fffbe6);
  border: 1px solid var(--ant-color-warning-border, #ffe58f);
}
.gate-state__title {
  margin: 0;
  font-weight: 600;
  color: var(--ant-color-warning-text, #ad6800);
}
.gate-cmd {
  margin: 0;
  padding: 8px 10px;
  border-radius: 6px;
  background: var(--ant-color-fill-quaternary, #fafafa);
  border: 1px solid var(--ant-color-border, #eee);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  line-height: 1.6;
  color: var(--ant-color-text);
  overflow-x: auto;
  white-space: pre;
}
.gate-form {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.gate-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  color: var(--ant-color-text-secondary, #888);
}
.gate-field input {
  width: 100%;
  padding: 7px 10px;
  font-size: 13px;
  border-radius: 6px;
  border: 1px solid var(--ant-color-border, #ddd);
  background: var(--wb-bg, #fff);
  color: var(--ant-color-text);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}
.gate-field input:focus {
  outline: none;
  border-color: var(--ant-color-primary, #1677ff);
}
.gate-scopes {
  margin: 0;
  padding: 0;
  border: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.gate-scopes legend {
  padding: 0 0 6px;
  font-size: 12px;
  color: var(--ant-color-text-secondary, #888);
}
.gate-scope {
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-size: 12px;
  color: var(--ant-color-text);
  cursor: pointer;
}
.gate-scope code {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--ant-color-fill-quaternary, #fafafa);
  border: 1px solid var(--ant-color-border, #eee);
}
.gate-scope__hint {
  color: var(--ant-color-text-tertiary, #999);
  font-size: 11px;
  overflow-wrap: anywhere;
}
.gate-btn {
  align-self: flex-start;
  padding: 7px 16px;
  font-size: 13px;
  border-radius: 6px;
  border: 1px solid var(--ant-color-border, #ddd);
  background: var(--wb-bg, #fff);
  color: var(--ant-color-text);
  cursor: pointer;
}
.gate-btn--primary {
  background: var(--ant-color-primary, #1677ff);
  border-color: var(--ant-color-primary, #1677ff);
  color: #fff;
}
.gate-btn:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}
.gate-msg {
  margin: 0;
  font-size: 11px;
  line-height: 1.6;
  color: var(--ant-color-text-secondary, #666);
  overflow-wrap: anywhere;
}
.gate-msg--err {
  padding: 8px 10px;
  border-radius: 6px;
  background: var(--ant-color-error-bg, #fff2f0);
  border: 1px solid var(--ant-color-error-border, #ffccc7);
  color: var(--ant-color-error-text, #cf1322);
}
.gate-warn {
  margin: 0;
  font-size: 11px;
  line-height: 1.6;
  color: var(--ant-color-text-tertiary, #999);
}
</style>
