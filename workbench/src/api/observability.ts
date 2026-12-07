/**
 * 观测与审计接口。打的是 `sdk/examples/demo_server`，走 `/demo` 代理。
 *
 * 两个面板都要能证明同一件事：**默认关**。所以每个 api 都给了"打开/关上"的开关，
 * 而不是只给一个"有数据"的读数——只给读数的话，面板会掩盖"没设钩子也照样有数"这种实现错误。
 */
import { demoCall } from './demoClient'

export interface MetricSampleDict {
  name: string
  kind: string
  value: number
  labels: Record<string, string>
  ts: number
  count: number
}

export interface MetricsState {
  /** 没设钩子时为 false：此时热路径连聚合字典都不建 */
  enabled: boolean
  /** 钩子抛异常丢掉的样本数 */
  dropped: number
  standard: { name: string; kind: string }[]
  samples: MetricSampleDict[]
}

export interface AuditEventDict {
  action: string
  actor: { subject_id: string; tenant_id: string | null; kind: string }
  resource: { type: string; id: string }
  outcome: string
  reason_code: string
  trace_id: string
  ts: number
  extra: Record<string, string>
}

export interface AuditState {
  required: { action: string; what: string }[]
  dropped: number
  recent: AuditEventDict[]
}

export const metricsApi = {
  /** 读当前聚合值（含 enabled / dropped） */
  state(): Promise<MetricsState> {
    return demoCall<MetricsState>('/metrics/state')
  },

  /** 开关钩子。关掉之后 `record` 仍然成功，但样本不再增长 */
  setHook(enabled: boolean): Promise<{ enabled: boolean; dropped: number }> {
    return demoCall<{ enabled: boolean; dropped: number }>('/metrics/hook', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ enabled }),
    })
  },

  /** 造一条计数 + 一次计时 */
  record(name: string, value: number): Promise<MetricsState> {
    return demoCall<MetricsState>('/metrics/record', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ name, value }),
    })
  },
}

export const auditApi = {
  state(): Promise<AuditState> {
    return demoCall<AuditState>('/audit/state')
  },

  emit(action: string, outcome: string): Promise<{ event: AuditEventDict; dropped: number }> {
    return demoCall<{ event: AuditEventDict; dropped: number }>('/audit/emit', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ action, outcome }),
    })
  },
}
