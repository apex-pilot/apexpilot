<script setup lang="ts">
/**
 * 使用方案页：把「零件」拼成一条能跑的链。
 *
 * 与前两页的分工（写在这里，是因为这三页最容易越长越像）：
 *   能力面板 —— 这个能力**有没有**、参数是什么、会报什么错（横向、逐项）
 *   SDK 说明 —— **是什么**、架构怎么分层、源码怎么读（向内、结构）
 *   使用方案 —— **怎么拼**成一个能跑的东西、什么时候该这么拼（纵向、端到端）
 *
 * 三步设计决定，都是拿「让人学到东西」换来的：
 *  1. 每一步都能单独勾掉，再点运行 —— 缺步骤的失败比任何一句「必须先入库」都清楚。
 *  2. 结果只显示**这一次**的真实返回，不预置样例数据；后端没起就如实报错。
 *  3. 跑不了的步骤不假装能跑，直接写明缺哪个端点（`blockedBy`）。
 */
import { computed, reactive, ref } from 'vue'
import ModelConfigBar from '@/components/ModelConfigBar.vue'
import { authApi } from '@/api/auth'
import { ensureModelConfig } from '@/utils/modelConfig'
import { RECIPES } from '@/workbench/recipes/catalog'
import type { RecipeStep } from '@/workbench/recipes/types'

type StepState = 'idle' | 'running' | 'ok' | 'error' | 'skipped' | 'blocked'

interface StepResult {
  state: StepState
  /** 这一步真实耗时（毫秒）。不展示「大概几十毫秒」这种估算 */
  ms?: number
  data?: unknown
  error?: string
}

const selectedId = ref(RECIPES[0]?.id ?? '')
const current = computed(() => RECIPES.find((r) => r.id === selectedId.value) ?? RECIPES[0])

/** 主章节 + 还涉及的章节，全部可点。一个方案横跨多章时不能只给一个链接。 */
const tutorialLinks = computed(() => [
  ...(current.value?.tutorial ? [current.value.tutorial] : []),
  ...(current.value?.tutorials ?? []),
])

/** 勾选状态按「方案:步骤」存，切换方案时各自保留，不会串味 */
const checked = reactive<Record<string, boolean>>({})
const results = reactive<Record<string, StepResult>>({})
const running = ref(false)

function key(stepId: string): string {
  return `${selectedId.value}:${stepId}`
}

function isOn(step: RecipeStep): boolean {
  const k = key(step.id)
  if (!(k in checked)) checked[k] = !step.optional
  return checked[k]
}

function toggle(step: RecipeStep): void {
  checked[key(step.id)] = !isOn(step)
}

function reset(): void {
  for (const k of Object.keys(results)) delete results[k]
}

/** 勾掉一个非可选步骤时给出的提醒：不是拦着，是让人知道自己在做什么 */
function skipWarning(step: RecipeStep): string {
  return isOn(step) ? '' : `已跳过：${step.because}`
}

/**
 * 跑之前探一次登录态。
 *
 * 只探测、**不自动重签**：有了登录门之后，「换一个身份」必须是用户显式做的事
 * （右上角退出再登录）。偷偷用另一个 subject 重签，会让顶栏显示的人和实际请求的
 * 人对不上 —— 那比一条 401 更难排查。
 *
 * 失败不抛：让后续步骤各自报 401，文案已经指向「退出后重新登录」，那是准确信息。
 */
async function ensureCredential(): Promise<void> {
  try {
    await authApi.whoami()
  } catch {
    // 失效就失效：步骤会带着 401 报出来，不该在这里吞掉变成一句「未知」
  }
}

async function runAll(): Promise<void> {
  if (!current.value || running.value) return
  reset()
  running.value = true
  await ensureCredential()
  // demo_server 的模型配置只存进程内存，重启就丢；跑之前重下发一次，
  // 否则第 0 步读到的是 scripted，而用户以为自己配过。
  await ensureModelConfig()
  const out: Record<string, unknown> = {}
  try {
    for (const step of current.value.steps) {
      if (!isOn(step)) {
        results[step.id] = { state: 'skipped' }
        continue
      }
      if (!step.run) {
        // 没有 run 就是「只讲不跑」。这里不造一个假成功——那会让整页的可信度归零
        results[step.id] = { state: 'blocked' }
        continue
      }
      results[step.id] = { state: 'running' }
      const started = performance.now()
      try {
        const data = await step.run({ out })
        out[step.id] = data
        results[step.id] = { state: 'ok', ms: Math.round(performance.now() - started), data }
      } catch (cause) {
        results[step.id] = {
          state: 'error',
          ms: Math.round(performance.now() - started),
          error: cause instanceof Error ? cause.message : String(cause),
        }
        // 前面失败就停：后面的步骤依赖它的产物，硬跑下去只会得到一串误导性的错误
        break
      }
    }
  } finally {
    running.value = false
  }
}

function pretty(value: unknown): string {
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

const STATE_TEXT: Record<StepState, string> = {
  idle: '待运行',
  running: '运行中…',
  ok: '通过',
  error: '失败',
  skipped: '已跳过',
  blocked: '不能跑',
}
</script>

<template>
  <div class="rp">
    <header class="rp-head">
      <h1 class="rp-title">使用方案</h1>
      <p class="rp-tagline">
        前两页讲「有什么」和「是什么」，这一页讲「怎么拼」。每一步都能勾掉再跑一次 ——
        缺一步的失败，比十句「必须先入库」更有说服力。
      </p>
      <p class="rp-note">
        所有步骤打的是本地 demo_server 的真实端点，页面上的数字来自这一次调用。
        后端没起就如实报错，不会给你一份预置的「成功」样例。
      </p>
      <p class="rp-caveat">
        默认跑的是 demo 的<strong>固定脚本</strong> provider（回显 + 一次工具调用），它不读上下文 ——
        所以勾掉中间某一步，产物会真的缺失，但下游输出不会变差。想让「依赖断了」真的显形，
        就在上面配一个自己的模型：那之后 /agent/run 改走真 provider，输出会跟着前一步的产物变。
      </p>
    </header>

    <ModelConfigBar />

    <div class="rp-body">
      <nav class="rp-list" aria-label="方案列表">
        <button
          v-for="r in RECIPES"
          :key="r.id"
          type="button"
          class="rp-item"
          :class="{ 'is-on': r.id === selectedId, 'is-overlay': r.overlay }"
          @click="selectedId = r.id; reset()"
        >
          <span class="rp-item__no">{{ r.no }}</span>
          <span class="rp-item__title">{{ r.title }}</span>
          <span v-if="r.overlay" class="rp-item__tag">叠加层</span>
        </button>
        <p class="rp-list__hint">
          ⑬ 不是并列的又一条路：它能叠到 ①–⑫ 任意一条方案之上。
        </p>
      </nav>

      <section v-if="current" class="rp-detail">
        <div class="rp-detail__head">
          <h2 class="rp-detail__title">{{ current.no }} {{ current.title }}</h2>
          <span v-if="current.overlay" class="rp-badge">叠加层</span>
          <div v-if="tutorialLinks.length" class="rp-tutorials">
            <a
              v-for="link in tutorialLinks"
              :key="link"
              class="rp-tutorial"
              :href="`../../sdk/docs/tutorial/${link}`"
              target="_blank"
              rel="noreferrer"
              :title="`对应教程：sdk/docs/tutorial/${link}（若点不开，就在仓库里直接打开这个路径）`"
            >
              📖 {{ link }}
            </a>
          </div>
        </div>
        <p class="rp-scenario">{{ current.scenario }}</p>

        <div class="rp-chain">
          <template v-for="(c, i) in current.chain" :key="c">
            <span class="rp-chain__node">{{ c }}</span>
            <span v-if="i < current.chain.length - 1" class="rp-chain__arrow">→</span>
          </template>
        </div>

        <div class="rp-actions">
          <button type="button" class="rp-btn rp-btn--primary" :disabled="running" @click="runAll">
            {{ running ? '运行中…' : '按选中步骤跑一遍' }}
          </button>
          <button type="button" class="rp-btn" :disabled="running" @click="reset">清空结果</button>
          <span class="rp-actions__hint">取消勾选某一步再跑，看后面的步骤怎么坏</span>
        </div>

        <ol class="rp-steps">
          <li
            v-for="(step, i) in current.steps"
            :key="step.id"
            class="rp-step"
            :class="`is-${results[step.id]?.state ?? 'idle'}`"
          >
            <div class="rp-step__head">
              <input
                :id="`step-${step.id}`"
                type="checkbox"
                class="rp-step__check"
                :checked="isOn(step)"
                @change="toggle(step)"
              />
              <label :for="`step-${step.id}`" class="rp-step__label">
                <span class="rp-step__no">{{ i + 1 }}</span>
                {{ step.label }}
              </label>
              <span class="rp-step__state">{{ STATE_TEXT[results[step.id]?.state ?? 'idle'] }}</span>
              <span v-if="results[step.id]?.ms !== undefined" class="rp-step__ms">
                {{ results[step.id]?.ms }} ms
              </span>
            </div>

            <p class="rp-step__what">{{ step.what }}</p>
            <p class="rp-step__because" :class="{ 'is-warn': skipWarning(step) }">
              {{ skipWarning(step) || step.because }}
            </p>

            <p v-if="step.blockedBy" class="rp-step__blocked">
              这一步现在跑不了：{{ step.blockedBy }}
            </p>

            <pre v-if="results[step.id]?.data !== undefined" class="rp-out">{{ pretty(results[step.id]?.data) }}</pre>
            <pre v-if="results[step.id]?.error" class="rp-out rp-out--err">{{ results[step.id]?.error }}</pre>
          </li>
        </ol>

        <div class="rp-block">
          <h3 class="rp-block__title">为什么不是另一种拼法</h3>
          <p class="rp-block__text">{{ current.tradeoff }}</p>
        </div>

        <div class="rp-block">
          <h3 class="rp-block__title">会踩的坑</h3>
          <ul class="rp-pitfalls">
            <li v-for="p in current.pitfalls" :key="p">{{ p }}</li>
          </ul>
        </div>

        <div class="rp-block">
          <h3 class="rp-block__title">相关能力</h3>
          <div class="rp-features">
            <a v-for="f in current.features" :key="f" class="rp-feature" :href="`?f=${f}`">{{ f }}</a>
          </div>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.rp {
  height: 100%;
  overflow: auto;
  padding: 24px;
  display: flex;
  flex-direction: column;
  gap: 18px;
}
.rp-head {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.rp-title {
  margin: 0;
  font-size: 20px;
  font-weight: 600;
  color: var(--ant-color-text);
}
.rp-tagline {
  margin: 0;
  font-size: 13px;
  color: var(--ant-color-text-secondary, #666);
}
.rp-note {
  margin: 0;
  font-size: 12px;
  color: var(--ant-color-text-tertiary, #999);
}
.rp-caveat {
  margin: 2px 0 0;
  padding: 8px 10px;
  border-radius: 6px;
  border: 1px solid var(--ant-color-warning-border, #ffe58f);
  background: var(--ant-color-warning-bg, #fffbe6);
  font-size: 12px;
  line-height: 1.7;
  color: var(--ant-color-warning-text, #ad6800);
}

.rp-body {
  display: grid;
  grid-template-columns: 260px minmax(0, 1fr);
  gap: 20px;
  align-items: start;
}

.rp-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  position: sticky;
  top: 0;
}
.rp-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 9px 10px;
  border: 1px solid var(--ant-color-border, #eee);
  border-radius: 8px;
  background: var(--wb-bg, #fff);
  cursor: pointer;
  text-align: left;
  font-size: 13px;
  color: var(--ant-color-text);
}
.rp-item:hover {
  border-color: var(--ant-color-primary, #1677ff);
}
.rp-item.is-on {
  border-color: var(--ant-color-primary, #1677ff);
  background: var(--ant-color-primary-bg, #e6f4ff);
}
.rp-item.is-overlay {
  border-style: dashed;
}
.rp-item__no {
  font-weight: 600;
}
.rp-item__title {
  flex: 1;
}
.rp-item__tag {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--ant-color-fill-secondary, #f5f5f5);
  color: var(--ant-color-text-secondary, #888);
}
.rp-list__hint {
  margin: 4px 0 0;
  font-size: 11px;
  line-height: 1.6;
  color: var(--ant-color-text-tertiary, #999);
}

.rp-detail {
  display: flex;
  flex-direction: column;
  gap: 14px;
  min-width: 0;
}
.rp-detail__head {
  display: flex;
  align-items: center;
  gap: 10px;
}
.rp-tutorials {
  margin-left: auto;
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 6px;
}
.rp-tutorial {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  color: var(--ant-color-text-secondary, #666);
  text-decoration: none;
  border: 1px solid var(--ant-color-border, #d9d9d9);
  border-radius: 4px;
  padding: 1px 6px;
  white-space: nowrap;
}
.rp-tutorial:hover {
  color: var(--ant-color-primary, #1677ff);
  border-color: var(--ant-color-primary, #1677ff);
}
.rp-detail__title {
  margin: 0;
  font-size: 17px;
  font-weight: 600;
}
.rp-badge {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--ant-color-warning-bg, #fffbe6);
  color: var(--ant-color-warning-text, #ad6800);
  border: 1px solid var(--ant-color-warning-border, #ffe58f);
}
.rp-scenario {
  margin: 0;
  font-size: 13px;
  color: var(--ant-color-text-secondary, #666);
}

.rp-chain {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.rp-chain__node {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  padding: 3px 8px;
  border-radius: 6px;
  background: var(--ant-color-fill-quaternary, #fafafa);
  border: 1px solid var(--ant-color-border, #eee);
  color: var(--ant-color-text);
}
.rp-chain__arrow {
  color: var(--ant-color-text-tertiary, #bbb);
  font-size: 12px;
}

.rp-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 0;
  border-top: 1px dashed var(--ant-color-border, #eee);
  border-bottom: 1px dashed var(--ant-color-border, #eee);
}
.rp-btn {
  padding: 6px 14px;
  font-size: 13px;
  border-radius: 6px;
  border: 1px solid var(--ant-color-border, #ddd);
  background: var(--wb-bg, #fff);
  color: var(--ant-color-text);
  cursor: pointer;
}
.rp-btn--primary {
  background: var(--ant-color-primary, #1677ff);
  border-color: var(--ant-color-primary, #1677ff);
  color: #fff;
}
.rp-btn:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}
.rp-actions__hint {
  font-size: 12px;
  color: var(--ant-color-text-tertiary, #999);
}

.rp-steps {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.rp-step {
  border: 1px solid var(--ant-color-border, #eee);
  border-left: 3px solid var(--ant-color-border, #eee);
  border-radius: 8px;
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 6px;
  background: var(--wb-bg, #fff);
}
.rp-step.is-ok {
  border-left-color: var(--ant-color-success, #52c41a);
}
.rp-step.is-error {
  border-left-color: var(--ant-color-error, #ff4d4f);
}
.rp-step.is-skipped {
  border-left-color: var(--ant-color-text-tertiary, #bbb);
  opacity: 0.75;
}
.rp-step.is-blocked {
  border-left-color: var(--ant-color-warning, #faad14);
}
.rp-step__head {
  display: flex;
  align-items: center;
  gap: 8px;
}
.rp-step__check {
  margin: 0;
}
.rp-step__label {
  flex: 1;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  display: flex;
  align-items: center;
  gap: 6px;
}
.rp-step__no {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  background: var(--ant-color-primary, #1677ff);
  color: #fff;
  font-size: 11px;
}
.rp-step__state {
  font-size: 12px;
  color: var(--ant-color-text-secondary, #888);
}
.rp-step__ms {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  color: var(--ant-color-text-tertiary, #999);
}
.rp-step__what {
  margin: 0;
  font-size: 12px;
  color: var(--ant-color-text);
}
.rp-step__because {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--ant-color-text-secondary, #777);
  padding-left: 8px;
  border-left: 2px solid var(--ant-color-border, #eee);
}
.rp-step__because.is-warn {
  color: var(--ant-color-warning-text, #ad6800);
  border-left-color: var(--ant-color-warning, #faad14);
}
.rp-step__blocked {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  padding: 6px 8px;
  border-radius: 6px;
  background: var(--ant-color-warning-bg, #fffbe6);
  color: var(--ant-color-warning-text, #ad6800);
}
.rp-out {
  margin: 2px 0 0;
  padding: 8px 10px;
  border-radius: 6px;
  background: var(--ant-color-fill-quaternary, #fafafa);
  border: 1px solid var(--ant-color-border, #eee);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  line-height: 1.55;
  /* 长结果在框内滚动，不撑破版面；也绝不裁掉（裁掉等于让人看不到真相） */
  max-height: 260px;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-all;
}
.rp-out--err {
  background: var(--ant-color-error-bg, #fff2f0);
  border-color: var(--ant-color-error-border, #ffccc7);
  color: var(--ant-color-error-text, #cf1322);
}

.rp-block {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.rp-block__title {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
}
.rp-block__text {
  margin: 0;
  font-size: 12px;
  line-height: 1.7;
  color: var(--ant-color-text-secondary, #666);
}
.rp-pitfalls {
  margin: 0;
  padding-left: 18px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.rp-pitfalls li {
  font-size: 12px;
  line-height: 1.7;
  color: var(--ant-color-text-secondary, #666);
}
.rp-features {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.rp-feature {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid var(--ant-color-border, #eee);
  color: var(--ant-color-primary, #1677ff);
  text-decoration: none;
}
.rp-feature:hover {
  background: var(--ant-color-primary-bg, #e6f4ff);
}
</style>
