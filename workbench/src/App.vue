<script setup lang="ts">
/**
 * 试验台外壳：登录门 + 三页切换（能力面板 / SDK 说明 / 使用方案）。
 *
 * 为什么先过登录门：demo 几乎所有端点都要凭证，没令牌时页面上的每个按钮都只会报
 * 401 —— 与其让人挨个面板撞一遍，不如在入口一次性说清「你现在是谁」。
 * 登录页只做一件事：调 `/auth/dev-token` 换令牌；它拦不住任何人，只是把这一步
 * 从「藏在 AUTH 条目里的一个按钮」变成显式的入口。
 *
 * 为什么切换放这里而不是各自加路由：整个工程只有「一页半」——
 * 列表页与详情页本来就在同一个 WorkbenchPage 里，为一页说明引入 vue-router
 * 会多出一堆与能力无关的目录约定。三个视图 + 一个查询参数就够。
 *
 * 为什么选中项要写进 URL：`?view=guide` 能把「看这一页」直接发给别人；
 * 能力面板那边继续用 `?f=feature.id`，两个参数互不干扰（`writeFeatureToUrl`
 * 基于当前 URL 改，不会把 `view` 抹掉）。
 */
import { ref, watch } from 'vue'
import WorkbenchPage from './pages/WorkbenchPage.vue'
import GuidePage from './pages/GuidePage.vue'
import RecipePage from './pages/RecipePage.vue'
import LoginPage from './pages/LoginPage.vue'
import { clearToken } from './api/client'
import type { Identity } from './api/auth'

type View = 'workbench' | 'guide' | 'recipe'

const VIEWS: { id: View; label: string }[] = [
  { id: 'workbench', label: '能力面板' },
  { id: 'guide', label: 'SDK 说明' },
  { id: 'recipe', label: '使用方案' },
]

function readView(): View {
  const raw = new URLSearchParams(window.location.search).get('view')
  const hit = VIEWS.find((v) => v.id === raw)
  return hit ? hit.id : 'workbench'
}

const view = ref<View>(readView())

/** null = 未登录（或登录态还在检查中）。这时整页交给 LoginPage 决定显示什么。 */
const identity = ref<Identity | null>(null)

function onAuthenticated(next: Identity): void {
  identity.value = next
}

/**
 * 退出：清令牌并回到登录页。
 *
 * 不整页 reload —— 用户可能正在某个方案上，刷新会把勾选与结果全丢掉。
 * 回到登录门再签一次，比整页重载干扰小得多。
 */
function logout(): void {
  clearToken()
  identity.value = null
}

watch(view, (next) => {
  const url = new URL(window.location.href)
  if (next === 'workbench') url.searchParams.delete('view')
  else url.searchParams.set('view', next)
  window.history.replaceState(null, '', url)
})
</script>

<template>
  <div class="app">
    <LoginPage v-if="!identity" @authenticated="onAuthenticated" />

    <template v-else>
      <nav class="app-tabs" role="tablist" aria-label="试验台视图">
        <button
          v-for="item in VIEWS"
          :key="item.id"
          type="button"
          role="tab"
          class="app-tab"
          :class="{ 'is-on': view === item.id }"
          :aria-selected="view === item.id"
          :title="`三页分工：面板逐项探测、说明讲全貌、方案讲怎么拼`"
          @click="view = item.id"
        >
          {{ item.label }}
        </button>

        <span class="app-id" :title="`tenant: ${identity.tenant ?? '（无）'}`">
          <code class="app-id__sub">{{ identity.subject }}</code>
          <span class="app-id__scopes">
            {{ identity.scopes.length ? identity.scopes.join(' · ') : '无 scope' }}
          </span>
          <button type="button" class="app-logout" @click="logout">退出</button>
        </span>
      </nav>
      <main class="app-body">
        <WorkbenchPage v-if="view === 'workbench'" />
        <GuidePage v-else-if="view === 'guide'" />
        <RecipePage v-else />
      </main>
    </template>
  </div>
</template>

<style scoped>
.app {
  height: 100%;
  display: flex;
  flex-direction: column;
  background: var(--wb-bg);
}

.app-tabs {
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  gap: 6px;
  height: 40px;
  padding: 0 20px;
  border-bottom: 1px solid var(--ant-color-border);
  background: var(--wb-bg-subtle);
}

.app-tab {
  height: 26px;
  padding: 0 12px;
  border: 1px solid transparent;
  border-radius: 13px;
  background: transparent;
  color: var(--ant-color-text-secondary);
  cursor: pointer;
  font-size: 13px;
}

.app-tab:hover {
  color: var(--ant-color-primary);
}

.app-tab.is-on {
  color: var(--ant-color-primary);
  background: var(--ant-color-primary-bg);
  border-color: var(--ant-color-primary);
}

/* 身份条：始终显示「现在是谁」，因为它是所有 401/403 的第一解释变量 */
.app-id {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.app-id__sub {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  color: var(--ant-color-text);
}
.app-id__scopes {
  font-size: 11px;
  color: var(--ant-color-text-tertiary, #999);
  max-width: 320px;
  overflow-wrap: anywhere;
}
.app-logout {
  padding: 2px 10px;
  font-size: 11px;
  border-radius: 999px;
  border: 1px solid var(--ant-color-border);
  background: transparent;
  color: var(--ant-color-text-secondary);
  cursor: pointer;
}
.app-logout:hover {
  color: var(--ant-color-primary);
  border-color: var(--ant-color-primary);
}

/* min-height: 0 是关键：否则子元素的 height:100% 会把整页顶出视口，出现双滚动条 */
.app-body {
  flex: 1 1 auto;
  min-height: 0;
}
</style>
