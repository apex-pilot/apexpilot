/**
 * 插件接口。打的是 `sdk/examples/demo_server`，走 `/demo` 代理。
 *
 * 加载器的返回里 `stage` 是最要紧的字段：它说明卡在预检的哪一步。
 * 只说「加载失败」的话，运维不知道该改 abi、改命名空间，还是改代码。
 */
import { demoCall } from './demoClient'

export interface LoadedPluginInfo {
  package: string
  module_id: string
  tools: string[]
}

export interface PluginList {
  loaded: LoadedPluginInfo[]
  /** 可试装的示例包名。demo 提供的两条路径：合格 / ABI 不兼容。 */
  samples: string[]
}

export interface PluginLoadReport {
  ok: boolean
  package: string
  module_id: string
  tools: string[]
  duration_ms: number
  /** import / contract / manifest / abi / duplicate / namespace / dependency / register / verify */
  stage: string | null
  reason: string
  remedy: string
}

export const pluginsApi = {
  /** 已装插件 + 可试装的示例包。无副作用。 */
  list: () => demoCall<PluginList>('/plugins'),

  /**
   * 真实装一个插件。失败**不是** HTTP 错误——它返回 200 + `ok:false`，
   * 因为「插件不合格」是可预期结果，宿主通常想装一批、跳过坏的。
   */
  load: (packageName: string) =>
    demoCall<PluginLoadReport>('/plugins/load', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ package: packageName }),
    }),
}
