/**
 * 面板运行状态：跑一次 tester、收事件、拿结果、可中止。
 *
 * 三类面板（form / stream / chat）的运行语义完全一样，差别只在输入与结果怎么摆。
 * 所以状态机只写一份——否则三份各自演化，中止与错误处理迟早不一致。
 */
import { ref, shallowRef } from 'vue'
import type { TesterEvent, TesterHandler, TesterOutcome } from './registry'

export function useTesterRun() {
  const running = ref(false)
  const events = ref<TesterEvent[]>([])
  const outcome = shallowRef<TesterOutcome | null>(null)
  let controller: AbortController | null = null

  async function run(handler: TesterHandler, input: Record<string, unknown>): Promise<void> {
    if (running.value) return
    running.value = true
    events.value = []
    outcome.value = null
    controller = new AbortController()
    try {
      outcome.value = await handler.run(
        input,
        (event) => {
          // 换新数组而不是 push：让 Vue 能可靠地触发更新（浅响应下 push 不一定被看到）
          events.value = [...events.value, event]
        },
        controller.signal,
      )
    } catch (error) {
      // handler 内部应当自己兜住异常；这里兜底，避免面板卡在「运行中」
      outcome.value = {
        ok: false,
        durationMs: 0,
        error: error instanceof Error ? error.message : String(error),
      }
    } finally {
      running.value = false
      controller = null
    }
  }

  function abort(): void {
    controller?.abort()
  }

  function reset(): void {
    events.value = []
    outcome.value = null
  }

  return { running, events, outcome, run, abort, reset }
}
