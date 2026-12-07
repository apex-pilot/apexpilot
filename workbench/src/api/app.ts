/**
 * 应用编排接口：`/app/orchestrate`。
 *
 * 四种编排（图 / 主管 / 任务分解 / 角色协作）在 SDK 里共用一套底座，
 * demo 暴露的是最容易观察的一种：角色协作按轮次交替发言。
 * 面板上要看的是 `transcript` 里角色是否**正确交替**、第二位是否看到第一位的发言——
 * 共享 messages 的实现会让第二个人看到「自己说过的话」，这里能直接看出来。
 */
import { demoCall } from './demoClient'

const JSON_HEADERS = { 'content-type': 'application/json' }

export interface OrchestrateReport {
  mode: string
  topic: string
  max_turns: number
  participants: string[]
  /** 形如 ``[产品] ...`` 的发言记录，按时间顺序 */
  transcript: string[]
  output: string | null
  steps: number
  path: string[]
  note: string
}

export const appApi = {
  orchestrate(topic: string, maxTurns = 4) {
    return demoCall<OrchestrateReport>('/app/orchestrate', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify({ topic, max_turns: maxTurns }),
    })
  },
}
