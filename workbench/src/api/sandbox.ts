/**
 * 沙箱接口。打的是 `sdk/examples/demo_server`，走 `/demo` 代理。
 *
 * 这里只有一个 GET 和一个 POST，但返回的 `enforced` 是本项最要紧的数据：
 * 它说明某个实现**实际**防住了什么。四个实现（进程内 / 子进程 / 容器 / microVM）
 * 的调用签名一样，只报「配了沙箱」等于让调用方去猜——而猜错的代价是
 * 「以为隔离了网络，实际没有」。
 */
import { demoCall } from './demoClient'

export interface SandboxEnforced {
  cpu_seconds: boolean
  wall_seconds: boolean
  memory_bytes: boolean
  max_output_bytes: boolean
  max_file_bytes: boolean
  max_processes: boolean
  network_isolated: boolean
  filesystem_isolated: boolean
}

export interface SandboxInfo {
  name: string
  isolation: string
  summary: string
  enforced: SandboxEnforced
  /** 降级原因。平台限制与配置写错都会体现在这里。 */
  notes: string[]
}

export interface SandboxProbeResult {
  sandbox: string
  ok: boolean
  value: unknown
  error: string | null
  duration_ms?: number
}

export interface EgressCheck {
  host: string
  port: number | null
  allowed: boolean
  /** 非空说明 `require()` 抛了 EgressDenied——需要短路的调用方靠这条字段判断 */
  require_error: string | null
}

export interface EgressResult {
  policy: { allow: { host: string; port: number | null }[]; allow_dns: boolean }
  is_empty: boolean
  checked: EgressCheck[]
  deny_all_probe: { host: string; allowed: boolean }
}

export const sandboxApi = {
  /** 各实现的能力矩阵。无副作用，可反复点。 */
  capabilities: () => demoCall<{ sandboxes: SandboxInfo[] }>('/sandbox'),

  /** 实测一次跨进程：让 subprocess 真的把 demo.echo 搬到另一个进程里跑。 */
  probe: () => demoCall<SandboxProbeResult>('/sandbox/probe', { method: 'POST' }),

  /**
   * 真跑 `EgressPolicy` 判定。`is_empty` 与 `deny_all_probe` 是重点：
   * 空策略恒为拒绝（fail-closed），这与「空即不限」的直觉相反。
   */
  egress: (payload: { policy?: unknown; targets?: unknown } = {}) =>
    demoCall<EgressResult>('/sandbox/egress', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(payload),
    }),
}
