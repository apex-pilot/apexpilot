/**
 * 策略与租户接口。打的是 `sdk/examples/demo_server`，走 `/demo` 代理。
 *
 * 两个端点分别对应 Q-12 的两半：`/policy/check` 是「这次操作能不能做」，
 * `/policy/tenant` 是「数据该落到哪个分域」。后者看起来只是个小工具，
 * 但它把 isolated / shared 两种拓扑收敛成了一个调用。
 */
import { demoCall } from './demoClient'

export interface PolicyCheckRequest {
  resource: string
  verb: string
  /** 资源的归属租户；不传则演示「忘填归属」被拒那条路径 */
  resource_tenant?: string
}

export interface PolicyPrincipal {
  subject: string
  tenant: string | null
  scopes: string[]
  anonymous: boolean
}

export interface PolicyCheckResult {
  allowed: boolean
  /** 命中的规则名（多条用顿号连接） */
  policy: string
  reason: string
  principal: PolicyPrincipal
}

export interface TenantKeyResult {
  isolation: string
  tenant_key: string | null
  subject?: string
  /** shared 拓扑下主体没有租户时出现 */
  error?: string
}

export const policyApi = {
  /** 三规则判定：匿名 → scope → 租户归属。 */
  check: (body: PolicyCheckRequest) =>
    demoCall<PolicyCheckResult>('/policy/check', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(body),
    }),

  /** 取当前请求的分域键：isolated 返回 app_id，shared 返回主体租户。 */
  tenant: () => demoCall<TenantKeyResult>('/policy/tenant'),
}
