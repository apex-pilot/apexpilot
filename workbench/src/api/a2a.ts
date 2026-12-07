/**
 * A2A 接口（智能体间协议，服务端侧）。打 `sdk/examples/demo_server`，走 `/demo` 代理。
 *
 * 与 `mcp.ts` 的差别值得说清：MCP 那里必须手写 fetch（accept 要同时列 json 与 sse，
 * 且 `result.isError` 与 JSON-RPC `error` 是两类语义）。A2A 这批只有普通 JSON-RPC
 * 请求-响应，HTTP 恒为 200、错误在 body 的 `error` 段里，`demoCall` 够用——
 * 不为了「看起来统一」而再抄一份 fetch。
 */
import { demoCall } from './demoClient'

const JSON_HEADERS = { 'content-type': 'application/json' }

export interface A2AAgentSkill {
  id: string
  name: string
  description: string
  tags: string[]
  examples: string[]
}

export interface A2AAgentCard {
  name: string
  description: string
  version: string
  url: string
  skills: A2AAgentSkill[]
  defaultInputModes: string[]
  defaultOutputModes: string[]
  /** 声明支持什么：本批 streaming / pushNotifications 都是 false，客户端据此决定轮询 */
  capabilities: Record<string, unknown>
}

export interface A2APart {
  kind: string
  text?: string
  data?: unknown
  file?: { name: string; mimeType: string; uri?: string; bytes?: string }
}

export interface A2AMessage {
  role: string
  parts: A2APart[]
  messageId: string
  taskId?: string
  contextId?: string
}

export interface A2ATaskStatus {
  state: string
  message?: A2AMessage
  timestamp: string
}

export interface A2AArtifact {
  name: string
  artifactId: string
  parts: A2APart[]
}

export interface A2ATask {
  id: string
  contextId: string
  status: A2ATaskStatus
  history: A2AMessage[]
  artifacts: A2AArtifact[]
  metadata: Record<string, unknown>
}

export interface A2ADemoStep {
  call: string
  /** 有 task 时才有 */
  state?: string
  task?: A2ATask
  /** 被拒绝的步骤带错误（如对终态任务取消） */
  error?: string
  code?: number
}

export interface A2ADemoReport {
  scenario: string
  steps: A2ADemoStep[]
  note: string
}

export interface A2ATaskList {
  context: string | null
  count: number
  tasks: A2ATask[]
  note: string
}

export interface A2ADemoOptions {
  /** complete / interactive / cancel / cancel-terminal；默认 complete */
  scenario?: string
  text?: string
}

export const a2aApi = {
  /** 能力声明。纯声明：不含任务数这类运行时字段，所以能缓存。 */
  card() {
    return demoCall<A2AAgentCard>('/a2a/card')
  },

  /** 跑一条完整链路，返回每一步的任务快照。 */
  demo(options: A2ADemoOptions = {}) {
    return demoCall<A2ADemoReport>('/a2a/demo', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify({ scenario: 'complete', ...options }),
    })
  },

  /** 本进程见过的任务（内存 store，重启即空）。 */
  tasks() {
    return demoCall<A2ATaskList>('/a2a/tasks')
  },
}
