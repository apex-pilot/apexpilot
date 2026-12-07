/**
 * 上下文组装接口。打的是 `sdk/examples/demo_server`，走 `/demo` 代理。
 *
 * 与 `/agent/compress` 的分界：压缩是"把历史变短"，组装是"按预算决定谁进谁不进"。
 * 两件事都会改消息序列，但前者可以无脑做（压完照样可能超），后者必须知道预算与优先级。
 */
import { demoCall } from './demoClient'

export interface AssembleRequest {
  /** 总预算（含 reserve_output） */
  budget?: number
  /** 留给模型输出的量，不能被输入吃掉 */
  reserve_output?: number
  /** 生成多少条历史占预算 */
  turns?: number
  /** 注入几条记忆（P2，高分） */
  memories?: number
  /** 注入几条知识片段（P2，低分，会先被丢） */
  knowledge?: number
  /** 几个工具 schema（P1） */
  tools?: number
}

export interface AssembleTrace {
  name: string
  priority: string
  tokens: number
  kept: boolean
  action: string
  note: string
}

export interface AssembleResult {
  budget: number
  reserve_output: number
  available: number
  tokens: number
  over_budget: boolean
  messages: number
  tools: number
  /** 被丢弃或被裁的层名——"那条记忆为什么没进上下文"的答案 */
  dropped: string[]
  notes: string[]
  /** 人读的台账（多行） */
  explain: string
  traces: AssembleTrace[]
}

function post<T>(path: string, body: unknown): Promise<T> {
  return demoCall<T>(path, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  })
}

export const contextApi = {
  /** 真跑一次 ContextAssembler.build，返回台账。 */
  assemble: (body: AssembleRequest) => post<AssembleResult>('/context/assemble', body),
}
