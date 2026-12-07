/**
 * 内核骨架接口：应用工厂与生命周期、多实例隔离。打的是 `sdk/examples/demo_server`。
 *
 * 这两个能力在能力矩阵里属于 `EXTRA`（框架骨架，不构成某项可独立交付的能力），
 * 但它们是「一个宿主进程跑多个应用」这件事的前提。做成可点面板的理由很直接：
 * 隔离成立与否，看测试通过说明不了**是哪一类容器**漏了；看逐项表一眼就知道。
 */
import { demoCall } from './demoClient'

export interface IsolationCheck {
  /** 容器名：tool_registry / event_bus / policy / task_queue / model_cache / modules */
  container: string
  /** A 上做了什么操作、B 上怎么读的——面板要让人能自己复核 */
  how: string
  /** true = B 没看见 A 的改动 */
  isolated: boolean
}

export interface IsolationReport {
  /** 六项全 true 才为 true：部分隔离等于没隔离 */
  isolated: boolean
  /** 全部实例的 app_id（顺序即创建顺序，第一个是基准） */
  apps: string[]
  app_count: number
  checks: IsolationCheck[]
  note: string
}

export interface LifecycleStep {
  step: string
  state: string
  app_id?: string
  tools?: number
  error?: string
}

export interface FactoryReport {
  app_id: string
  steps: LifecycleStep[]
  /** 已 shutdown 的 app 再 startup 必须被拒 */
  restart_rejected: boolean
  /** 非法 Settings 必须在启动前被挡下 */
  settings_invalid_rejected: boolean
  note: string
}

export const kernelApi = {
  /** 同进程建 N 个 app（2~4）：六类容器互不可见。 */
  instanceIsolation(appCount = 2) {
    return demoCall<IsolationReport>('/kernel/instance-isolation', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ app_count: appCount }),
    })
  },

  /** create_app → startup → shutdown，外加两条拒绝路径。 */
  appFactory(appName = 'demo-factory') {
    return demoCall<FactoryReport>('/kernel/app-factory', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ app_name: appName }),
    })
  },
}
