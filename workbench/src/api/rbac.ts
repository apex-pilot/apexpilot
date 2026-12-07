/**
 * 细粒度权限（RBAC / ABAC）接口。打的是 `sdk/examples/demo_server`，走 `/demo` 代理。
 *
 * 与 `auth` 的分工：那边是「有没有 token / 有没有 scope」（粗粒度准入），这里是
 * 「这个主体在本租户里能不能碰这条资源」（细粒度）。所以这里的 403 是**正常业务结果**，
 * 不是登录态失效——面板上要能把它和 401 区分开。
 */
import { demoCall } from './demoClient'

export interface RbacRole {
  name: string
  /** `resource:action`，可能带 `*` 通配 */
  capabilities: string[]
  /** 单链继承的父角色名；null = 不继承 */
  inherits: string | null
  /** null = 全局角色（所有租户可用） */
  tenant_id: string | null
}

export interface RbacAssignment {
  tenant: string
  subject: string
  roles: string[]
}

export interface RbacPolicy {
  name: string
  effect: 'allow' | 'deny'
  capability: string
  tenants: string[]
  /** 要求 action.context.owner == 发起方主体 */
  owner_only: boolean
  context_equals: Record<string, unknown>
  require_scopes: string[]
}

export interface RbacState {
  tenant: string
  subject: string
  subject_roles: string[]
  /** 展开继承链后的实际能力，面板直接显示它而不是让人自己算 */
  subject_capabilities: string[]
  roles: RbacRole[]
  assignments: RbacAssignment[]
  policies: RbacPolicy[]
  note: string
}

export interface RbacCheckResult {
  capability: string
  /** 最终结论：allow / deny / abstain */
  effect: 'allow' | 'deny' | 'abstain'
  /** 策略层的结论——排查时第一个要回答的是「角色没过还是策略没过」 */
  policy_effect: 'allow' | 'deny' | 'abstain'
  /** ok / insufficient_capability / policy_denied / policy_unavailable */
  reason_code: string
  reason: string
  roles: string[]
  matched: string[]
}

export interface RbacCheckInput {
  resource: string
  verb: string
  /** 资源归属者；配合 owner_only 策略演示「只能改自己的」 */
  owner?: string
  /** 环境条件；配合 context_equals 策略 */
  env?: string
}

export interface RbacAssignResult {
  subject: string
  tenant: string
  roles: string[]
  capabilities: string[]
}

function post<T>(path: string, body: unknown): Promise<T> {
  return demoCall<T>(path, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  })
}

export const rbacApi = {
  /** 角色表 + 分配 + 本租户策略 + 当前主体实际拿到的 capability。 */
  state: () => demoCall<RbacState>('/rbac/state'),

  /** 判一次「能不能做这件事」。403 不会以异常形式出现——判定结果就是返回值。 */
  check: (input: RbacCheckInput) => post<RbacCheckResult>('/rbac/check', input),

  /**
   * 改角色分配（服务端要求调用者持有 `user:*`）。
   *
   * 传空数组 = 收掉全部角色：面板要能演示"降权"，只演示加权会让人以为权限只增不减。
   */
  assign: (subject: string, roles: string[]) =>
    post<RbacAssignResult>('/rbac/assign', { subject, roles }),
}
