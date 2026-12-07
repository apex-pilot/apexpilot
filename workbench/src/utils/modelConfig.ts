/**
 * 运行时模型配置的本地副本，以及「进页面就恢复」的逻辑。
 *
 * 为什么需要这一层：demo_server 的配置只存进程内存（不落盘是刻意的，磁盘上留一份
 * 明文 key 不可接受），重启就回到脚本 provider。但用户填过一次的东西不该每次重填，
 * 所以浏览器这边留一份，进页面 / 跑方案前自动重下发一次。
 *
 * 职责边界：服务端是唯一生效点，这里只是缓存。判断「到底生效了没有」必须看
 * `getConfig()` 返回的 `provider`，不能看 localStorage——两边可能不一致。
 *
 * 安全：key 只存本机 localStorage，只发给 localhost 的 demo_server。这不是生产做法；
 * 生产应该由服务端持有凭证，浏览器永远看不到 key。
 */
import { modelApi, type ModelConfigInput, type ModelConfigState } from '@/api/model'

const STORAGE_KEY = 'apex.modelConfig'

export type StoredModelConfig = ModelConfigInput

/** 读本地缓存。坏数据一律当「没有」，不让一条脏 JSON 把整页卡住。 */
export function loadStored(): StoredModelConfig | null {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw) as Partial<StoredModelConfig>
    if (!parsed.api_key || !parsed.model || !parsed.base_url) return null
    return {
      kind: parsed.kind === 'anthropic' ? 'anthropic' : 'openai-compat',
      vendor: parsed.vendor ?? 'openai-compat',
      model: parsed.model,
      base_url: parsed.base_url,
      api_key: parsed.api_key,
      timeout: parsed.timeout,
      max_tokens: parsed.max_tokens,
    }
  } catch {
    return null
  }
}

/** 写本地缓存。隐私模式下 localStorage 会直接抛，静默降级为「只对本会话生效」。 */
export function saveStored(config: StoredModelConfig | null): void {
  try {
    if (!config) localStorage.removeItem(STORAGE_KEY)
    else localStorage.setItem(STORAGE_KEY, JSON.stringify(config))
  } catch {
    // 不抛：存不下不该阻断「这次已经生效」这件事
  }
}

/**
 * 确保服务端知道我们的配置。
 *
 * 顺序很重要：**先下发、再读**。只读的话，demo_server 重启后拿到的永远是 `scripted`，
 * 而浏览器里还留着上次填的值——用户会以为配置一直在。
 *
 * 失败不抛：配置问题应该由后续步骤各自报出来，而不是在这里吞掉变成一句「未知」。
 */
export async function ensureModelConfig(): Promise<ModelConfigState | null> {
  const stored = loadStored()
  if (stored) {
    try {
      await modelApi.setConfig(stored)
    } catch {
      // 端点不可达 / 参数被拒：交给 getConfig 与真实调用去暴露，不在这里编状态
    }
  }
  try {
    return await modelApi.getConfig()
  } catch {
    return null
  }
}
