/**
 * 测试器注册表：把 manifest 里的 `tester.preset` 映射到**真实调用**。
 *
 * 为什么 manifest 只写 preset、不写代码：
 *
 * - yaml 保持纯数据，改配置不需要懂前端；
 * - 所有真实调用都必须经过 `src/api/*.ts`（四件套第④件的强制点），
 *   面板里不存在绕过 api 层直接 fetch 的路径；
 * - 同一个 preset 可以被多个 manifest 复用（比如列表类接口都走 `tasks.list`）。
 *
 * `apiModule` 字段不是装饰：界面上「接口模块」区块直接展示它，用来证明
 * 「这个面板调的就是那个 api 函数」，而不是另写一套只给演示用的假代码。
 */
import { tasksApi } from '@/api/tasks'
import { a2aApi } from '@/api/a2a'
import { agentkitApi } from '@/api/agentkit'
import { chatApi } from '@/api/chat'
import { authApi } from '@/api/auth'
import { connectorApi } from '@/api/connector'
import { contextApi } from '@/api/context'
import { eventsApi } from '@/api/events'
import { knowledgeApi } from '@/api/knowledge'
import { libraryApi } from '@/api/library'
import { mcpApi, McpRpcError } from '@/api/mcp'
import { memoryApi } from '@/api/memory'
import { policyApi } from '@/api/policy'
import { kernelApi } from '@/api/kernel'
import { rbacApi } from '@/api/rbac'
import { collectEvents } from '@/api/wsEvents'
import { pluginsApi } from '@/api/plugins'
import { sandboxApi, type SandboxInfo } from '@/api/sandbox'
import { sessionApi } from '@/api/session'
import { modelApi } from '@/api/model'
import { middlewareApi } from '@/api/middleware'
import { setToken } from '@/api/client'
import { auditApi, metricsApi } from '@/api/observability'
import { appApi } from '@/api/app'

export interface TesterEvent {
  /** 毫秒时间戳，用于在时间轴上排序 */
  at: number
  label: string
  detail?: string
  /** 结构化载荷，可展开查看 */
  data?: unknown
}

export interface TesterOutcome {
  ok: boolean
  durationMs: number
  data?: unknown
  error?: string
  /** 从后端响应里提取的错误码；没有则为空 */
  errorCode?: string
}

export type TesterEmit = (event: TesterEvent) => void

export interface TesterHandler {
  /** 面板标题上显示的名字 */
  label: string
  /** 归属的 api 模块（四件套第④件的展示位） */
  apiModule: string
  /** 是否真的会打后端。自检类 handler 标 false，界面上要明示。 */
  hitsBackend: boolean
  run(
    input: Record<string, unknown>,
    emit: TesterEmit,
    signal?: AbortSignal,
  ): Promise<TesterOutcome>
}

function now(): number {
  return Date.now()
}

/**
 * 从异常里抠出错误码。
 *
 * 先认 HTTP 状态码（`HTTP_401`），再认后端给的蛇形码（`TASK_NOT_FOUND`）。
 * 顺序不能反：`HTTP 401` 里那个 `HTTP` 单独也能匹配蛇形规则，先认它就会得到
 * 一个没意义的 `HTTP` 码，与 manifest 里声明的 `HTTP_401` 对不上。
 */
export function extractErrorCode(error: unknown): string | undefined {
  const message = error instanceof Error ? error.message : String(error)
  const http = message.match(/\b(4\d\d|5\d\d)\b/)
  if (http) return `HTTP_${http[1]}`
  const snake = message.match(/\b[A-Z][A-Z0-9_]{2,}\b/)
  if (snake && snake[0] !== 'HTTP') return snake[0]
  return undefined
}

function countItems(data: unknown): string {
  if (Array.isArray(data)) return `${data.length} 条`
  if (data && typeof data === 'object') {
    const record = data as Record<string, unknown>
    if (Array.isArray(record.items)) return `${record.items.length} 条`
    if (typeof record.total === 'number') return `共 ${record.total} 条`
    return `${Object.keys(record).length} 个字段`
  }
  return '无返回体'
}

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))

/**
 * MCP 专用的错误码提取。
 *
 * 不能直接用 `extractErrorCode`：它按「HTTP 状态码 → 蛇形码」的顺序抠正则，
 * 而 MCP 的失败可能是 `JSON-RPC -32602` 这类**协议错误码**——里面既没有 4xx，
 * 正则还会把 `JSON` 这个大写词当成后端蛇形码返回。两套编号混着认，
 * 面板上显示的码就永远是错的，照它去查日志也查不到。
 */
function mcpErrorCode(error: unknown): string | undefined {
  if (error instanceof McpRpcError) return `JSONRPC_${error.code}`
  return extractErrorCode(error)
}

/** 能力名 → 中文标签。顺序与服务端 ``Enforced`` 的字段一一对应。 */
const SANDBOX_FLAGS = [
  ['cpu_seconds', 'CPU 时间'],
  ['wall_seconds', '墙钟超时'],
  ['memory_bytes', '内存上限'],
  ['max_output_bytes', '输出上限'],
  ['max_file_bytes', '文件大小'],
  ['max_processes', '进程数'],
  ['network_isolated', '网络隔离'],
  ['filesystem_isolated', '文件系统隔离'],
] as const

/**
 * 把一个实现的能力摊成一行：「强制的」与「没强制的」都列。
 *
 * 刻意把「没强制」也贴出来：面板上看不到缺项时，那个实现看起来是完美的，
 * 而缺了哪几项恰好就是「换实现之后少了什么」的答案。
 */
function describeSandbox(box: SandboxInfo): string {
  const on: string[] = []
  const off: string[] = []
  for (const [key, label] of SANDBOX_FLAGS) {
    const bucket = box.enforced[key] ? on : off
    bucket.push(label)
  }
  return `生效：${on.join('、') || '无'}｜不生效：${off.join('、') || '无'}`
}

export const TESTER_REGISTRY: Record<string, TesterHandler> = {
  /** 真实后端调用：任务列表。无副作用，适合作为第一个可跑通的功能。 */
  'app.orchestrate': {
    label: '多 Agent 角色协作',
    apiModule: 'src/api/app.ts · appApi.orchestrate',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const topic = String(input.topic ?? '把 SDK 的可观测性补齐').trim() || '把 SDK 的可观测性补齐'
      const maxTurns = Number(input.max_turns ?? 4)
      emit({ at: now(), label: 'appApi.orchestrate()', detail: `topic=${topic} max_turns=${maxTurns}` })
      try {
        const data = await appApi.orchestrate(topic, maxTurns)
        // 共享 messages 的实现会让第二位在历史里看到「自己说过的话」，
        // 这里用「前两条来自不同角色」作为最直观的证据。
        const alternating =
          data.transcript.length >= 2 && data.transcript[0].slice(0, 4) !== data.transcript[1].slice(0, 4)
        emit({
          at: now(),
          label: '响应到达',
          detail: `${data.transcript.length} 条发言 / ${data.steps} 轮 · 角色交替=${alternating}`,
        })
        return { ok: true, durationMs: performance.now() - started, data: { ...data, alternating } }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'agentkit.resume': {
    label: '审批中断与恢复',
    apiModule: 'src/api/agentkit.ts · agentkitApi.resume',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const approver = String(input.approver ?? 'alice').trim() || 'alice'
      const target = String(input.target ?? 'prod.yaml').trim() || 'prod.yaml'
      emit({ at: now(), label: 'agentkitApi.resume()', detail: `approver=${approver} target=${target}` })
      try {
        const data = await agentkitApi.resume({ approver, target })
        // 两条硬证据：副作用只发生一次，且同一审批的第二次恢复被拒。
        const once = data.side_effects.commit_executions === 1
        const fenced = data.resume_again.rejected === true
        emit({
          at: now(),
          label: '响应到达',
          detail: `commit_executions=${data.side_effects.commit_executions} · 二次恢复被拒=${fenced}`,
        })
        return { ok: true, durationMs: performance.now() - started, data: { ...data, once, fenced } }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'tasks.list': {
    label: '任务列表',
    apiModule: 'src/api/tasks.ts · tasksApi.list',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const limit = Number(input.limit ?? 10)
      emit({ at: now(), label: 'tasksApi.list()', detail: `limit=${limit}` })
      try {
        const data = await tasksApi.list({ limit } as never)
        const outcome = { ok: true, durationMs: performance.now() - started, data }
        emit({ at: now(), label: '响应到达', detail: countItems(data) })
        return outcome
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /**
   * 签发开发令牌。这是四件套里唯一**有副作用**的 preset：成功后写登录态，
   * 后面 whoami / usage 两个面板直接可用。
   *
   * 回显只给 token 前缀：完整 token 出现在截图里就等于泄露——而面板截图是最
   * 容易被贴进 issue 和群聊的东西。
   */
  'auth.devtoken': {
    label: '签发开发令牌',
    apiModule: 'src/api/auth.ts · authApi.issueDevToken',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const sub = String(input.sub ?? '').trim()
      if (!sub) {
        emit({ at: now(), label: '参数缺失', detail: 'sub 不能为空' })
        return { ok: false, durationMs: 0, error: 'sub 不能为空', errorCode: 'HTTP_400' }
      }
      const tenant = String(input.tenant ?? '').trim()
      // 逗号、空格、全角逗号都当分隔符——粘贴 scope 列表时几乎不会用同一种
      const scopes = String(input.scopes ?? '')
        .split(/[,，\s]+/)
        .map((item) => item.trim())
        .filter(Boolean)

      emit({
        at: now(),
        label: 'authApi.issueDevToken()',
        detail: `sub=${sub} tenant=${tenant || '(无)'} scopes=[${scopes.join(', ')}]`,
      })
      try {
        const data = await authApi.issueDevToken({
          sub,
          tenant: tenant || undefined,
          scopes,
        })
        setToken(data.access_token)
        emit({ at: now(), label: '已写入登录态', detail: '后续面板自动带上该 token' })
        return {
          ok: true,
          durationMs: performance.now() - started,
          data: {
            access_token: `${data.access_token.slice(0, 24)}…（已截断，完整值在登录态里）`,
            token_type: data.token_type,
          },
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /** 查当前登录态。没有 token 时会 401——这正是「认证真的生效了」的证据。 */
  'auth.whoami': {
    label: '查当前身份',
    apiModule: 'src/api/auth.ts · authApi.whoami',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({ at: now(), label: 'authApi.whoami()', detail: '读本地登录态' })
      try {
        const data = await authApi.whoami()
        emit({
          at: now(),
          label: '响应到达',
          detail: `sub=${data.subject} tenant=${data.tenant ?? '(无)'} scopes=${data.scopes.length}`,
        })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /** 用量汇总。读的是 meter 的累计值，重复调会看到 calls 增长。 */
  'auth.usage': {
    label: '用量汇总',
    apiModule: 'src/api/auth.ts · authApi.usage',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({ at: now(), label: 'authApi.usage()' })
      try {
        const data = await authApi.usage()
        emit({
          at: now(),
          label: '响应到达',
          detail: `calls=${data.totals.calls} routes=${data.by_route.length} dropped=${data.dropped}`,
        })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /** 非流式模型调用。路由与配额都在服务端 ModelGateway 里判，前端不重复判。 */
  'model.invoke': {
    label: '模型调用（非流式）',
    apiModule: 'src/api/model.ts · modelApi.invoke',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const model = String(input.model ?? 'smart').trim() || 'smart'
      const message = String(input.message ?? '').trim()
      if (!message) {
        emit({ at: now(), label: '参数缺失', detail: 'message 不能为空' })
        return { ok: false, durationMs: 0, error: 'message 不能为空', errorCode: 'HTTP_400' }
      }
      emit({ at: now(), label: 'modelApi.invoke()', detail: `model=${model}` })
      try {
        const data = await modelApi.invoke(model, message)
        emit({
          at: now(),
          label: '响应到达',
          detail: `${data.usage.total_tokens} tokens · finish=${data.finish_reason ?? '-'}`,
        })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /**
   * 流式模型调用。
   *
   * 逐片 emit，但**故意不假装是实时推送**：demo 的传输层把响应收齐才返回，
   * 所以这里所有片的时间戳几乎相同——那是事实，显示成渐次到达就是骗人。
   * 真 SSE 在事件网关（Q-13）做，届时这里改成读 ReadableStream。
   */
  'model.stream': {
    label: '模型调用（流式）',
    apiModule: 'src/api/model.ts · modelApi.stream',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const model = String(input.model ?? 'smart').trim() || 'smart'
      const message = String(input.message ?? '').trim()
      if (!message) {
        emit({ at: now(), label: '参数缺失', detail: 'message 不能为空' })
        return { ok: false, durationMs: 0, error: 'message 不能为空', errorCode: 'HTTP_400' }
      }
      emit({ at: now(), label: 'modelApi.stream()', detail: `model=${model}` })
      try {
        const data = await modelApi.stream(model, message)
        data.chunks.forEach((piece, index) => {
          emit({
            at: now(),
            label: `第 ${index + 1} 片`,
            detail: piece.length > 40 ? `${piece.slice(0, 40)}…` : piece,
          })
        })
        emit({
          at: now(),
          label: data.streamed ? '流式传输' : '一次性传输（服务端逐片产生，但未推流）',
          detail: `共 ${data.chunks.length} 片 · ${data.usage.total_tokens} tokens`,
        })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /** 配额状态。窗口与累计两档并列显示——正是裁决要求的口径。 */
  'model.provider': {
    label: 'Agent 走模型网关',
    apiModule: 'src/api/model.ts · modelApi.governed',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const model = String(input.model ?? 'smart').trim() || 'smart'
      const message = String(input.message ?? '').trim() || '你好'
      emit({ at: now(), label: 'modelApi.governed()', detail: `model=${model}` })
      try {
        const data = await modelApi.governed(model, message)
        emit({
          at: now(),
          label: '对外的名字',
          detail: `${data.model}（底层 ${data.vendor_model}，不对外暴露）`,
        })
        emit({
          at: now(),
          label: '能力透传',
          detail: `tools=${data.capabilities.supports_tools} · streaming=${data.capabilities.supports_streaming}`,
        })
        const billed = data.ledger
          .map((item) => `${item.name}: ${item.before} → ${item.after} (+${item.delta})`)
          .join(' · ')
        emit({ at: now(), label: '账本前后', detail: billed || '该主体不受配额限制' })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'model.openai-compat': {
    label: 'OpenAI 兼容协议适配器',
    apiModule: 'src/api/model.ts · modelApi.probeOpenAiCompat',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const model = String(input.model ?? 'deepseek-chat').trim() || 'deepseek-chat'
      const baseUrl = String(input.base_url ?? 'https://api.deepseek.com').trim()
      const vendor = String(input.vendor ?? 'deepseek').trim() || 'openai-compat'
      emit({ at: now(), label: 'modelApi.probeOpenAiCompat()', detail: `${model} @ ${baseUrl}` })
      try {
        const data = await modelApi.probeOpenAiCompat(model, baseUrl, vendor)
        emit({
          at: now(),
          label: '计量归属',
          detail: `${data.model_id}（vendor=${data.vendor}；供应商名由你决定，适配器不预设）`,
        })
        emit({
          at: now(),
          label: '能力声明',
          detail: `tools=${data.capabilities.supports_tools} · vision=${data.capabilities.supports_vision}（vision 恒 false：图片块会被丢弃）`,
        })
        emit({
          at: now(),
          label: '凭证状态',
          detail: data.configured
            ? '环境里有 OPENAI_API_KEY'
            : '未配凭证 —— 只能验证装配，不能验证真实调用',
        })
        emit({ at: now(), label: '注意', detail: data.note })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'model.anthropic': {
    label: 'Anthropic Messages 协议适配器',
    apiModule: 'src/api/model.ts · modelApi.probeAnthropic',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const model = String(input.model ?? 'claude-3-5-sonnet-latest').trim()
      const baseUrl = String(input.base_url ?? 'https://api.anthropic.com').trim()
      const vendor = String(input.vendor ?? 'anthropic').trim() || 'anthropic'
      const maxTokens = Number(input.max_tokens ?? 1024) || 1024
      emit({
        at: now(),
        label: 'modelApi.probeAnthropic()',
        detail: `${model} @ ${baseUrl} · max_tokens=${maxTokens}`,
      })
      try {
        const data = await modelApi.probeAnthropic(model, baseUrl, vendor, maxTokens)
        emit({
          at: now(),
          label: '计量归属',
          detail: `${data.model_id}（vendor=${data.vendor}；适配器不预设供应商）`,
        })
        emit({
          at: now(),
          label: '协议差异',
          detail: `system 走顶层 · tool_use/tool_result 是 content block · max_tokens=${data.max_tokens} 必填`,
        })
        emit({
          at: now(),
          label: '能力声明',
          detail: `tools=${data.capabilities.supports_tools} · vision=${data.capabilities.supports_vision}（vision 恒 false）`,
        })
        emit({
          at: now(),
          label: '凭证状态',
          detail: data.configured
            ? '环境里有 ANTHROPIC_API_KEY'
            : '未配凭证 —— 只能验证装配，不能验证真实调用',
        })
        emit({ at: now(), label: '注意', detail: data.note })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'model.runtime-config': {
    label: '运行时模型配置（接自己的模型）',
    apiModule: 'src/api/model.ts · modelApi.setConfig / getConfig / clearConfig',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      try {
        const before = await modelApi.getConfig()
        emit({
          at: now(),
          label: 'modelApi.getConfig()',
          detail: `当前 provider = ${before.provider}`,
        })

        // 故意用空 key：验证「参数不合法当场拒绝」，同时**不改动**现有配置。
        // 能力面板是来验端点的，不该顺手把使用方案页的设置改掉。
        let rejected = ''
        try {
          await modelApi.setConfig({
            kind: 'openai-compat',
            vendor: 'demo',
            model: String(input.model ?? 'demo'),
            base_url: 'https://example.invalid',
            api_key: '',
          })
        } catch (error) {
          rejected = error instanceof Error ? error.message : String(error)
        }
        emit({
          at: now(),
          label: '空 api_key 被拒',
          detail: rejected || '（没被拒 —— 说明校验失效了）',
        })

        const after = await modelApi.getConfig()
        emit({
          at: now(),
          label: '状态未被改动',
          detail: `provider 仍是 ${after.provider}；要真配置请去「使用方案」页顶部`,
        })
        return {
          ok: true,
          durationMs: performance.now() - started,
          data: { before, after, rejected },
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'model.quota': {
    label: '配额状态',
    apiModule: 'src/api/model.ts · modelApi.quota',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({ at: now(), label: 'modelApi.quota()', detail: '读当前主体的各档用量' })
      try {
        const data = await modelApi.quota()
        const summary = data.limits
          .map((item) => `${item.name}: ${item.used}/${item.limit}`)
          .join(' · ')
        emit({
          at: now(),
          label: '响应到达',
          detail: summary || '该主体不受配额限制',
        })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /**
   * 韧性三件事一次跑完：重试 → 降级 → 熔断跳过。
   *
   * 三步必须连着做。单看「重试成功」看不出降级有没有配；单看「降级成功」看不出
   * 熔断是不是真的把 provider 摘干净了（可能只是又超时了一次）。只有三步的事件
   * 连起来，才说明三个策略串在同一条调用链上。
   */
  'model.resilience': {
    label: '韧性（重试/降级/熔断）',
    apiModule: 'src/api/model.ts · modelApi.resilience',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      try {
        emit({ at: now(), label: 'modelApi.resilience()', detail: '读配置与熔断实时状态' })
        const state = await modelApi.resilience()
        const flaky = state.routes.find((item) => item.name === 'flaky')
        emit({
          at: now(),
          label: '配置',
          detail: flaky
            ? `flaky：重试 ${flaky.retry?.max_attempts ?? 0} 次 → ${
                flaky.fallbacks.join(' → ') || '无降级'
              }；熔断阈值 ${flaky.breaker?.failure_threshold ?? '—'}`
            : '没有 flaky 路由',
        })

        emit({ at: now(), label: '第 1 步：只坏 1 次', detail: '期望重试后由主路由答，不降级' })
        await modelApi.setFlaky(1)
        const retried = await modelApi.tryRoute('flaky')
        emit({
          at: now(),
          label: '结果',
          detail: `${retried.ok ? '成功' : retried.code}：${retried.text ?? retried.message ?? ''}`,
        })

        emit({ at: now(), label: '第 2 步：一直坏', detail: '期望重试耗尽 → 降级到 smart' })
        await modelApi.setFlaky(99)
        const failedOver = await modelApi.tryRoute('flaky')
        emit({
          at: now(),
          label: '结果',
          detail: `${failedOver.ok ? '成功' : failedOver.code}：${
            failedOver.text ?? failedOver.message ?? ''
          }`,
        })

        emit({ at: now(), label: '第 3 步：再调一次', detail: '期望熔断打开，不触网直接降级' })
        const before = failedOver.flaky.calls
        const skipped = await modelApi.tryRoute('flaky')
        emit({
          at: now(),
          label: '结果',
          detail: `${skipped.ok ? '成功' : skipped.code}；flaky 累计调用 ${
            skipped.flaky.calls
          } 次（上一步 ${before} 次，相同 = 没触网）`,
        })

        return {
          ok: true,
          durationMs: performance.now() - started,
          data: { state, retried, failedOver, skipped },
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /**
   * 文档入库。切分策略按需选——同一篇文章用三种策略切，块数与边界差异直接可见，
   * 比读文档讲「结构优先更保语义」有说服力。
   */
  'knowledge.ingest': {
    label: '文档入库',
    apiModule: 'src/api/knowledge.ts · knowledgeApi.ingest',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const docId = String(input.doc_id ?? '').trim()
      const text = String(input.text ?? '').trim()
      if (!docId) {
        emit({ at: now(), label: '参数缺失', detail: 'doc_id 不能为空' })
        return { ok: false, durationMs: 0, error: 'doc_id 不能为空', errorCode: 'HTTP_400' }
      }
      if (!text) {
        emit({ at: now(), label: '参数缺失', detail: 'text 不能为空' })
        return { ok: false, durationMs: 0, error: 'text 不能为空', errorCode: 'HTTP_400' }
      }
      const chunker = String(input.chunker ?? 'structure').trim() || 'structure'
      const maxChars = Number(input.max_chars ?? 800)
      const overlap = Number(input.overlap ?? 100)
      emit({
        at: now(),
        label: 'knowledgeApi.ingest()',
        detail: `doc=${docId} chunker=${chunker} max=${maxChars} overlap=${overlap}`,
      })
      try {
        const data = await knowledgeApi.ingest({
          doc_id: docId,
          title: String(input.title ?? '').trim() || docId,
          text,
          chunker,
          max_chars: maxChars,
          overlap,
        })
        emit({
          at: now(),
          label: '响应到达',
          detail: `${data.chunks} 块 · ${data.dimension} 维 · 策略 ${data.chunker}`,
        })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /**
   * 知识库检索。重排策略可选，用来对比排序差异。
   *
   * 面板上把 reranker 从 keyword 换成 none，能看到分数从「融合分」变成「纯向量分」——
   * 这就是重排在起作用，而不是只换了个名字。
   */
  'knowledge.search': {
    label: '知识库检索',
    apiModule: 'src/api/knowledge.ts · knowledgeApi.search',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const query = String(input.query ?? '').trim()
      if (!query) {
        emit({ at: now(), label: '参数缺失', detail: 'query 不能为空' })
        return { ok: false, durationMs: 0, error: 'query 不能为空', errorCode: 'HTTP_400' }
      }
      const topK = Number(input.top_k ?? 3)
      const reranker = String(input.reranker ?? 'keyword').trim() || 'keyword'
      emit({
        at: now(),
        label: 'knowledgeApi.search()',
        detail: `query=${query} top_k=${topK} reranker=${reranker}`,
      })
      try {
        const data = await knowledgeApi.search(query, topK, reranker)
        data.hits.forEach((hit, index) => {
          const where = hit.heading ? `${hit.title} / ${hit.heading}` : hit.title
          emit({
            at: now(),
            label: `第 ${index + 1} 条 · ${hit.score.toFixed(3)}`,
            detail: `${hit.chunk_id} · ${where}`,
          })
        })
        if (!data.hits.length) {
          emit({ at: now(), label: '无命中', detail: '库里可能还没有文档' })
        }
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /** 库概况。chunks 与 vectors 不一致说明入库中途失败过（孤儿向量或孤儿块）。 */
  'knowledge.stats': {
    label: '知识库概况',
    apiModule: 'src/api/knowledge.ts · knowledgeApi.stats',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({ at: now(), label: 'knowledgeApi.stats()' })
      try {
        const data = await knowledgeApi.stats()
        emit({
          at: now(),
          label: '响应到达',
          detail: `${data.documents} 文档 · ${data.chunks} 块 · ${data.vectors} 向量 · 一致 ${data.consistent}`,
        })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'memory.put': {
    label: '写入记忆',
    apiModule: 'src/api/memory.ts · memoryApi.put',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const scopeType = String(input.scope_type ?? 'user').trim() || 'user'
      const scopeId = String(input.scope_id ?? '').trim()
      const kind = String(input.kind ?? '').trim()
      const key = String(input.key ?? '').trim()
      const rawValue = String(input.value_json ?? '').trim()

      for (const [name, value] of [
        ['scope_id', scopeId],
        ['kind', kind],
        ['key', key],
        ['value_json', rawValue],
      ] as const) {
        if (!value) {
          emit({ at: now(), label: '参数缺失', detail: `${name} 不能为空` })
          return { ok: false, durationMs: 0, error: `${name} 不能为空`, errorCode: 'HTTP_400' }
        }
      }

      // 先在本地解一次：JSON.parse 失败说明用户填错了，没必要发请求再让后端报 400
      let value: unknown
      try {
        value = JSON.parse(rawValue)
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: 'value_json 解析失败', detail: message })
        return {
          ok: false,
          durationMs: 0,
          error: `value_json 不是合法 JSON：${message}`,
          errorCode: 'HTTP_400',
        }
      }

      const expectedRaw = String(input.expected_version ?? '').trim()
      const text = String(input.text ?? '').trim() || null
      emit({
        at: now(),
        label: 'memoryApi.put()',
        detail: `${scopeType}/${scopeId} · ${kind}.${key}${expectedRaw ? ` · 期望 v${expectedRaw}` : ''}`,
      })
      try {
        const data = await memoryApi.put({
          scope_type: scopeType,
          scope_id: scopeId,
          kind,
          key,
          value,
          text,
          ...(expectedRaw ? { expected_version: Number(expectedRaw) } : {}),
        })
        emit({ at: now(), label: '响应到达', detail: `v${data.version}（覆盖则递增）` })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },
  'memory.items': {
    label: '记忆列表',
    apiModule: 'src/api/memory.ts · memoryApi.items',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const scopeType = String(input.scope_type ?? 'user').trim() || 'user'
      const scopeId = String(input.scope_id ?? '').trim()
      if (!scopeId) {
        emit({ at: now(), label: '参数缺失', detail: 'scope_id 不能为空' })
        return { ok: false, durationMs: 0, error: 'scope_id 不能为空', errorCode: 'HTTP_400' }
      }
      const kind = String(input.kind ?? '').trim() || undefined
      const prefix = String(input.prefix ?? '').trim() || undefined
      const limitRaw = String(input.limit ?? '').trim()
      emit({
        at: now(),
        label: 'memoryApi.items()',
        detail: `${scopeType}/${scopeId}${kind ? ` kind=${kind}` : ''}${prefix ? ` prefix=${prefix}` : ''}`,
      })
      try {
        const data = await memoryApi.items(scopeType, scopeId, {
          kind,
          prefix,
          ...(limitRaw ? { limit: Number(limitRaw) } : {}),
        })
        emit({ at: now(), label: '响应到达', detail: `${data.count} 条` })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },
  'memory.recall': {
    label: '记忆召回',
    apiModule: 'src/api/memory.ts · memoryApi.recall',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const scopeType = String(input.scope_type ?? 'user').trim() || 'user'
      const scopeId = String(input.scope_id ?? '').trim()
      const query = String(input.query ?? '').trim()
      if (!scopeId) {
        emit({ at: now(), label: '参数缺失', detail: 'scope_id 不能为空' })
        return { ok: false, durationMs: 0, error: 'scope_id 不能为空', errorCode: 'HTTP_400' }
      }
      if (!query) {
        emit({ at: now(), label: '参数缺失', detail: 'query 不能为空' })
        return { ok: false, durationMs: 0, error: 'query 不能为空', errorCode: 'HTTP_400' }
      }
      const topK = Number(String(input.top_k ?? '').trim() || 5)
      const kind = String(input.kind ?? '').trim() || undefined
      emit({
        at: now(),
        label: 'memoryApi.recall()',
        detail: `${scopeType}/${scopeId} · 「${query}」 top_k=${topK}`,
      })
      try {
        const data = await memoryApi.recall(scopeType, scopeId, query, topK, kind)
        emit({
          at: now(),
          label: '响应到达',
          detail: `${data.hits.length} 条 · ${data.semantic ? '向量召回' : '降级子串'}`,
        })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },
  'kernel.instance-isolation': {
    label: '多实例隔离',
    apiModule: 'src/api/kernel.ts · kernelApi.instanceIsolation',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      // 输入框是真实参数：2~4 个实例都能验（多于两个只是多一组对照）
      const rawCount = Number(input.app_count ?? 2)
      const appCount = Number.isFinite(rawCount) ? Math.max(2, Math.min(4, rawCount)) : 2
      emit({
        at: now(),
        label: 'kernelApi.instanceIsolation()',
        detail: `同进程建 ${appCount} 个 app，逐项验证六类容器`,
      })
      try {
        const data = await kernelApi.instanceIsolation(appCount)
        if (data.isolated) {
          emit({
            at: now(),
            label: '六类容器全部隔离 ✓',
            detail: `${data.checks.length} 项逐项验证：在 A 上改动，B 看不见`,
          })
        } else {
          // 逐项列出漏的那几个：只说「没隔离」等于不给线索
          const leaked = data.checks.filter((check) => !check.isolated)
          for (const check of leaked) {
            emit({ at: now(), label: `泄漏 · ${check.container}`, detail: check.how })
          }
          emit({ at: now(), label: '存在容器泄漏 ✗', detail: `${leaked.length} 项未隔离` })
        }
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },
  'kernel.app-factory': {
    label: '应用工厂与生命周期',
    apiModule: 'src/api/kernel.ts · kernelApi.appFactory',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const appName = String(input.app_name ?? '').trim() || 'demo-factory'
      emit({
        at: now(),
        label: 'kernelApi.appFactory()',
        detail: `create(${appName}) → startup → shutdown`,
      })
      try {
        const data = await kernelApi.appFactory(appName)
        for (const step of data.steps) {
          emit({
            at: now(),
            label: `${step.step} · ${step.state}`,
            detail: step.error ?? '',
          })
        }
        const healthy = data.restart_rejected && data.settings_invalid_rejected
        emit({
          at: now(),
          label: healthy ? '生命周期与两条拒绝路径均符合预期 ✓' : '有检查未通过 ✗',
          detail: healthy
            ? 'shutdown 后不可再 startup；非法 Settings 启动即被拒'
            : '见上方各步',
        })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },
  'agentkit.tool-schema': {
    label: '工具定义与参数校验',
    apiModule: 'src/api/agentkit.ts · agentkitApi.toolSchema',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const text = String(input.text ?? '').trim() || 'hi'
      const rawTimes = Number(input.times ?? 2)
      const times = Number.isFinite(rawTimes) ? rawTimes : 2
      emit({
        at: now(),
        label: 'agentkitApi.toolSchema()',
        detail: `text=${text} · times=${times}（同一数值再以字符串传一次）`,
      })
      try {
        const data = await agentkitApi.toolSchema(text, times)
        const params = data.schema.parameters as { required?: string[] }
        emit({
          at: now(),
          label: 'Schema 生成',
          detail: `${data.schema.name} · required=${JSON.stringify(params.required ?? [])}`,
        })
        emit({
          at: now(),
          label: data.rejected_ok ? '非法参数被拒 ✓' : '非法参数未被拒 ✗',
          detail: data.rejected || '没有拒绝（本应被拒）',
        })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },
  'policy.check': {
    label: '策略判定',
    apiModule: 'src/api/policy.ts · policyApi.check',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const resource = String(input.resource ?? '').trim()
      const verb = String(input.verb ?? '').trim()
      if (!resource || !verb) {
        emit({ at: now(), label: '参数缺失', detail: 'resource 与 verb 都不能为空' })
        return {
          ok: false,
          durationMs: 0,
          error: 'resource 与 verb 都不能为空',
          errorCode: 'HTTP_400',
        }
      }
      const tenantRaw = String(input.resource_tenant ?? '').trim()
      emit({
        at: now(),
        label: 'policyApi.check()',
        detail: `${verb} ${resource}${tenantRaw ? ` · 归属 ${tenantRaw}` : ' · 未声明归属'}`,
      })
      try {
        const data = await policyApi.check({
          resource,
          verb,
          ...(tenantRaw ? { resource_tenant: tenantRaw } : {}),
        })
        emit({
          at: now(),
          label: data.allowed ? '放行' : '拒绝',
          detail: data.allowed ? data.policy : data.reason,
        })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },
  'policy.tenant': {
    label: '租户分域键',
    apiModule: 'src/api/policy.ts · policyApi.tenant',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({ at: now(), label: 'policyApi.tenant()' })
      try {
        const data = await policyApi.tenant()
        emit({
          at: now(),
          label: '响应到达',
          detail: `${data.isolation} → ${data.tenant_key ?? '（无）'}`,
        })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /**
   * MCP 握手：协议版本协商 + capabilities 声明。
   *
   * 不做这一步，后面两条就只是「两个普通的 HTTP POST」——版本协商是 MCP 与
   * 自定义 RPC 唯一的行为差别，面板得能看见它协商出了哪个版本。
   */
  'mcp.initialize': {
    label: 'MCP 握手',
    apiModule: 'src/api/mcp.ts · mcpApi.initialize',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const clientName = String(input.client_name ?? '').trim() || 'apexpilot-workbench'
      emit({
        at: now(),
        label: 'mcpApi.initialize()',
        detail: `clientInfo.name=${clientName}`,
      })
      try {
        const data = await mcpApi.initialize(clientName)
        emit({
          at: now(),
          label: '版本协商完成',
          detail: `protocolVersion=${data.protocolVersion}`,
        })
        emit({
          at: now(),
          label: '能力声明',
          detail: `tools.listChanged=${String(data.capabilities?.tools?.listChanged)}（false = 装配后清单不变，不发变更通知）`,
        })
        emit({
          at: now(),
          label: 'serverInfo',
          detail: `${data.serverInfo?.name} v${data.serverInfo?.version}`,
        })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: mcpErrorCode(error),
        }
      }
    },
  },

  /**
   * 工具清单。**只含 manifest 白名单里的工具**（Q-11：默认不暴露）。
   *
   * 面板逐个列出来是为了能一眼核对「声明了几个」与「实际上来几个」——
   * 清单与 manifest 并集不等就是装配 bug，而这件事只有对着清单数才看得出来。
   */
  'mcp.tools.list': {
    label: '工具清单',
    apiModule: 'src/api/mcp.ts · mcpApi.listTools',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({ at: now(), label: 'mcpApi.listTools()' })
      try {
        const data = await mcpApi.listTools()
        data.tools.forEach((tool, index) => {
          emit({
            at: now(),
            label: `${index + 1}. ${tool.name}`,
            detail: tool.description,
          })
        })
        if (!data.tools.length) {
          emit({
            at: now(),
            label: '清单为空',
            detail: '没有模块在 manifest 里声明 mcp.tools —— 这是合法的（默认不暴露），不是错误',
          })
        }
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: mcpErrorCode(error),
        }
      }
    },
  },

  /**
   * 调一个工具。这里要能同时看清两类失败，所以刻意区分了：
   *
   * - 抛 `McpRpcError` = 这次调用本身不成立（工具名不存在 / 参数结构非法）；
   * - 返回 `isError: true` = 调用成立、业务失败。
   *
   * 两者的面板表现不同（errorCode 分别是 `JSONRPC_-32602` 与 `tool_error`），
   * 因为处理方式不同：前者要改参数，后者重发一次也不会好。
   */
  'mcp.tools.call': {
    label: '调用工具',
    apiModule: 'src/api/mcp.ts · mcpApi.callTool',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const name = String(input.name ?? '').trim()
      if (!name) {
        emit({ at: now(), label: '参数缺失', detail: 'name 不能为空' })
        return {
          ok: false,
          durationMs: 0,
          error: 'name 不能为空',
          errorCode: 'invalid_arguments',
        }
      }

      let args: Record<string, unknown> = {}
      const rawInput = input.arguments
      if (typeof rawInput === 'string' && rawInput.trim()) {
        try {
          const parsed: unknown = JSON.parse(rawInput)
          if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
            throw new Error('必须是 JSON 对象')
          }
          args = parsed as Record<string, unknown>
        } catch (error) {
          const message = error instanceof Error ? error.message : String(error)
          emit({ at: now(), label: 'arguments 解析失败', detail: message })
          return {
            ok: false,
            durationMs: 0,
            error: `arguments 不是合法 JSON 对象：${message}`,
            errorCode: 'invalid_arguments',
          }
        }
      } else if (rawInput && typeof rawInput === 'object' && !Array.isArray(rawInput)) {
        args = rawInput as Record<string, unknown>
      }

      emit({
        at: now(),
        label: 'mcpApi.callTool()',
        detail: `name=${name} arguments=${JSON.stringify(args)}`,
      })
      try {
        const data = await mcpApi.callTool(name, args)
        const text = (data.content ?? []).map((item) => item.text).join('\n')
        if (data.isError) {
          emit({
            at: now(),
            label: 'result.isError = true',
            detail: '调用成立、业务失败（这是协议内的结果，不是 HTTP 错误）',
          })
          return {
            ok: false,
            durationMs: performance.now() - started,
            data,
            error: text || '工具执行失败',
            errorCode: 'tool_error',
          }
        }
        emit({ at: now(), label: 'result.isError = false', detail: text })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: mcpErrorCode(error),
        }
      }
    },
  },

  /**
   * MCP **客户端**：后端真起一个内联 stdio server 走完握手。
   *
   * 与上面三项的区别：那三项是「本应用**当 server**」，预期值是本应用自己的工具；
   * 这一项是「本应用**当 client**」，预期值来自另一个进程——所以 `output` 变了才说明
   * 真跑通了，写死一个字符串也能过的话就成了自检。
   */
  'mcp.client': {
    label: 'MCP 客户端（stdio 真跑）',
    apiModule: 'src/api/mcp.ts · mcpApi.probeClient',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const text = String(input.text ?? '').trim() || 'hello'
      emit({ at: now(), label: 'mcpApi.probeClient()', detail: `text=${text}` })
      try {
        const data = await mcpApi.probeClient(text)
        emit({
          at: now(),
          label: 'initialize 完成',
          detail: `server=${data.server} protocol=${data.protocol_version}`,
        })
        emit({
          at: now(),
          label: 'tools/list + tools/call',
          detail: `tools=[${data.tools.join(', ')}] output=${data.output}`,
        })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: mcpErrorCode(error),
        }
      }
    },
  },

  /**
   * 沙箱能力矩阵。**每一项都要能看出真假**——只看到「配了沙箱」没有意义。
   */
  'sandbox.capabilities': {
    label: '沙箱能力矩阵',
    apiModule: 'src/api/sandbox.ts · sandboxApi.capabilities',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({ at: now(), label: 'sandboxApi.capabilities()' })
      try {
        const data = await sandboxApi.capabilities()
        for (const box of data.sandboxes) {
          emit({
            at: now(),
            label: `${box.name} · ${box.isolation}`,
            detail: describeSandbox(box),
          })
          for (const note of box.notes) {
            emit({ at: now(), label: '说明', detail: note })
          }
          if (!box.enforced.network_isolated) {
            emit({
              at: now(),
              label: '网络未隔离',
              detail: `${box.name} 做不到 network=none；要真隔离得注册容器实现`,
            })
          }
        }
        if (!data.sandboxes.length) {
          emit({ at: now(), label: '没有可用实现', detail: '注册表为空？' })
        }
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /**
   * 跨进程实测。「能力矩阵」是声明，「这一步」是证明，两者必须对得上。
   */
  'sandbox.probe': {
    label: '跨进程实测',
    apiModule: 'src/api/sandbox.ts · sandboxApi.probe',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({
        at: now(),
        label: 'sandboxApi.probe()',
        detail: '让 subprocess 真的把 demo.echo 搬到另一个进程',
      })
      try {
        const data = await sandboxApi.probe()
        if (data.ok) {
          emit({
            at: now(),
            label: '跨进程执行成功',
            detail: `${data.duration_ms ?? '?'} ms · ${JSON.stringify(data.value)}`,
          })
        } else {
          emit({ at: now(), label: '执行失败', detail: data.error ?? '未知原因' })
        }
        return {
          ok: data.ok,
          durationMs: performance.now() - started,
          data,
          error: data.ok ? undefined : data.error ?? '执行失败',
          errorCode: data.ok ? undefined : 'tool_error',
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /**
   * 真 SSE。与 `model.stream` 的关键差别不在内容，而在**帧到达时间**：
   * 那边拿到的是聚合数组，所有片几乎同时出现在时间轴上；这里每帧在收到的那一刻
   * 就 emit，所以时间轴上的间隔就是真实推送节奏。
   *
   * `signal` 直接透传给 fetch：面板的「停止」要能真的掐断请求，而不是停止渲染
   * 一个已经在跑的请求——后者会让「可中止」变成假象。
   */
  'model.sse': {
    label: '模型调用（真 SSE）',
    apiModule: 'src/api/model.ts · modelApi.streamSse',
    hitsBackend: true,
    async run(input, emit, signal) {
      const started = performance.now()
      const model = String(input.model ?? 'smart').trim() || 'smart'
      const message = String(input.message ?? '').trim()
      const delayMs = Number(input.delay_ms ?? 60)
      if (!message) {
        emit({ at: now(), label: '参数缺失', detail: 'message 不能为空' })
        return { ok: false, durationMs: 0, error: 'message 不能为空', errorCode: 'HTTP_400' }
      }
      emit({
        at: now(),
        label: 'modelApi.streamSse()',
        detail: `model=${model} delay=${delayMs}ms/片`,
      })
      try {
        const frames = await modelApi.streamSse(model, message, {
          delayMs,
          signal,
          onFrame: (frame) => {
            const data = frame.data as Record<string, unknown>
            let detail = ''
            if (frame.event === 'chunk') {
              const text = String(data.text ?? '')
              detail = `#${data.index ?? '?'} ${text.length > 40 ? `${text.slice(0, 40)}…` : text}`
            } else if (frame.event === 'done') {
              const usage = (data.usage ?? {}) as Record<string, number>
              detail = `${data.chunks ?? '?'} 片 · ${usage.total_tokens ?? 0} tokens`
            } else {
              detail = JSON.stringify(frame.data)
            }
            emit({ at: frame.at, label: `event: ${frame.event}`, detail })
          },
        })
        const chunks = frames.filter((frame) => frame.event === 'chunk').length
        const gap = frames.length >= 2 ? frames[frames.length - 1].at - frames[0].at : 0
        emit({
          at: now(),
          label: gap > 5 ? '真流式：帧是陆续到达的' : '帧几乎同时到达（可能是反代把流攒了）',
          detail: `共 ${frames.length} 帧（chunk ${chunks}）· 首末间隔 ${gap}ms`,
        })
        return {
          ok: chunks > 0 && gap > 0,
          durationMs: performance.now() - started,
          data: { frames, gapMs: gap },
          error: chunks > 0 ? undefined : '没有收到任何 chunk 帧',
          errorCode: chunks > 0 ? undefined : 'NO_CHUNK',
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        const aborted = error instanceof Error && error.name === 'AbortError'
        emit({ at: now(), label: aborted ? '已中止' : '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: aborted ? 'ABORTED' : extractErrorCode(error),
        }
      }
    },
  },

  /**
   * 会话池的借还。一次点击做三件事：借前快照 → 连借两次 → 借后快照。
   *
   * 为什么必须点两次：只借一次看不出「池」在干什么——借一条新建一条，和直接 new
   * 没有任何区别。第二次的 `session_id` 与 `created` 都不变，才是复用真的发生了。
   */
  'session.pool': {
    label: '会话池借还',
    apiModule: 'src/api/session.ts · sessionApi.stats / borrow',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const holdMs = Number(input.hold_ms ?? 0)
      emit({ at: now(), label: 'sessionApi.stats()', detail: '借之前的池快照' })
      try {
        const before = await sessionApi.stats()
        emit({
          at: now(),
          label: '池状态',
          detail: `idle=${before.idle} in_use=${before.in_use} created=${before.created}`,
        })

        emit({ at: now(), label: 'sessionApi.borrow() 第 1 次', detail: `hold=${holdMs}ms` })
        const first = await sessionApi.borrow(holdMs)
        emit({
          at: now(),
          label: `拿到会话 #${first.session_id}`,
          detail: first.reused ? '复用已有会话' : '新建了一条会话',
        })

        emit({ at: now(), label: 'sessionApi.borrow() 第 2 次', detail: `hold=${holdMs}ms` })
        const second = await sessionApi.borrow(holdMs)
        const reused = second.session_id === first.session_id && second.created === first.created
        emit({
          at: now(),
          label: reused ? `复用了会话 #${second.session_id}` : '又新建了一条会话',
          detail: `created ${first.created} → ${second.created}｜hits=${second.hits}`,
        })

        const after = await sessionApi.stats()
        emit({
          at: now(),
          label: '池状态',
          detail: `idle=${after.idle} in_use=${after.in_use} created=${after.created} borrowed=${after.borrowed}`,
        })
        return {
          ok: reused,
          durationMs: performance.now() - started,
          data: { before, first, second, after },
          error: reused ? undefined : '两次借到的会话不同，复用没有生效',
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /**
   * 并发上限实测。串行点击永远撞不到上限，所以这里必须一次发出 n 个并发请求。
   *
   * 判定用「成功数 ≤ 上限」而不是「有没有超时」：万一将来把上限调大，n 小于上限时
   * 全成功也是**正确**的，不该判失败。
   */
  'session.limits': {
    label: '并发上限实测',
    apiModule: 'src/api/session.ts · sessionApi.burst',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const n = Number(input.n ?? 4)
      const holdMs = Number(input.hold_ms ?? 300)
      emit({ at: now(), label: 'sessionApi.burst()', detail: `n=${n} hold=${holdMs}ms` })
      try {
        const data = await sessionApi.burst(n, holdMs)
        emit({
          at: now(),
          label: '并发结束',
          detail: `成功 ${data.ok} 条，被挡住 ${data.timeout} 条（上限 ${data.max_size}）`,
        })
        data.results.forEach((item, index) => {
          emit({
            at: now(),
            label: `#${index + 1} ${item.ok ? '借到' : '被挡住'}`,
            detail: item.ok ? `会话 #${item.session_id}｜${item.duration_ms}ms` : item.error ?? '未知原因',
          })
        })
        const capped = data.ok <= data.max_size
        return {
          ok: capped,
          durationMs: performance.now() - started,
          data,
          error: capped ? undefined : `成功 ${data.ok} 条，超过上限 ${data.max_size}`,
          errorCode: capped ? undefined : 'SESSION_POOL_OVERFLOW',
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /**
   * 上下文压缩。面板最该被看见的是 `note` 这一栏：它把「压了 / 没压 / 压失败退成截断」
   * 三种状态区分开——只看 `after < before` 的话，降级和正常压缩长得一模一样。
   */
  'agentkit.compress': {
    label: '上下文压缩',
    apiModule: 'src/api/agentkit.ts · agentkitApi.compress',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const failRaw = input.fail
      const options = {
        turns: Number(input.turns ?? 8),
        threshold: Number(input.threshold ?? 6),
        keep_recent: Number(input.keep_recent ?? 2),
        fail: failRaw === true || failRaw === 'true',
      }
      emit({
        at: now(),
        label: 'agentkitApi.compress()',
        detail: `${options.turns} 轮 / 阈值 ${options.threshold} / 保留 ${options.keep_recent}`,
      })
      try {
        const data = await agentkitApi.compress(options)
        emit({
          at: now(),
          label: `${data.before} → ${data.after} 条`,
          detail: `压掉 ${data.summarized} 条｜模型调用 ${data.model_calls} 次`,
        })
        emit({
          at: now(),
          label: data.cached ? '命中摘要缓存' : data.used_model ? '调了一次模型' : '没有调模型',
          detail: data.note || '—',
        })
        if (data.summary) emit({ at: now(), label: '摘要', detail: data.summary })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /**
   * 入站幂等。一次点击投两遍**同一条**消息（同一个 external_id）：
   * 第一遍 accepted、第二遍 duplicate。重复投递不是错误，是正常结果。
   *
   * 默认每次生成新的 external_id：固定不变的话，第二次点击第一投就已经是
   * duplicate，面板上会分不清「重复是本次造成的」还是「上次遗留的」。
   */
  'connector.ingest': {
    label: '入站幂等',
    apiModule: 'src/api/connector.ts · connectorApi.inbound',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const externalId = String(input.external_id ?? '').trim() || `m-${Date.now()}`
      const body = {
        external_id: externalId,
        sender: String(input.sender ?? '').trim() || 'alice',
        text: String(input.text ?? '').trim() || '在吗',
        channel: String(input.channel ?? '').trim() || 'echo',
      }
      emit({
        at: now(),
        label: 'connectorApi.inbound() 第 1 次',
        detail: `external_id=${externalId}`,
      })
      try {
        const first = await connectorApi.inbound(body)
        emit({
          at: now(),
          label: first.accepted ? '收下了（首次）' : '已经是重复投递',
          detail: `key=${first.key}`,
        })

        emit({ at: now(), label: 'connectorApi.inbound() 第 2 次', detail: '同一条消息重发' })
        const second = await connectorApi.inbound(body)
        emit({
          at: now(),
          label: second.duplicate ? '识别为重复，没有处理第二遍' : '又被当成新消息（去重没生效）',
          detail: second.duplicate
            ? `首次于 ${new Date((second.first_seen_at ?? 0) * 1000).toLocaleTimeString()}`
            : `key=${second.key}`,
        })

        return {
          ok: first.accepted && second.duplicate,
          durationMs: performance.now() - started,
          data: { first, second },
          error: first.accepted && second.duplicate ? undefined : '幂等没有按预期生效',
          errorCode: first.accepted && second.duplicate ? undefined : 'dedupe_broken',
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /**
   * 出站投递与熔断。连投 `times` 次，看第 4 次是不是变成 `circuit_open`。
   *
   * 为什么默认先复位：不复位的话第二次点击第一投就是 `circuit_open`，
   * 面板上就只能看到「一直被拒」，看不到「closed → open」这个过程。
   */
  'connector.deliver': {
    label: '出站投递与熔断',
    apiModule: 'src/api/connector.ts · connectorApi.send / reset',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const times = Number(input.times ?? 4)
      const failRaw = input.fail
      const fail = failRaw === true || failRaw === 'true'
      const resetRaw = input.reset_first
      const resetFirst = resetRaw === undefined || resetRaw === true || resetRaw === 'true'
      const text = String(input.text ?? '').trim() || '收到'

      try {
        if (resetFirst) {
          await connectorApi.reset()
          emit({ at: now(), label: 'connectorApi.reset()', detail: '先把熔断复位到 closed' })
        }

        const results = []
        for (let index = 1; index <= times; index += 1) {
          emit({
            at: now(),
            label: `connectorApi.send() 第 ${index} 次`,
            detail: fail ? 'fail=true（通道必失败）' : '正常投递',
          })
          const result = await connectorApi.send({ text, fail })
          results.push(result)
          emit({
            at: now(),
            label: result.ok
              ? `投递成功 · ${result.external_id}`
              : result.error_code === 'circuit_open'
                ? '被熔断拦下（请求没发出去）'
                : `投递失败 · ${result.error_code}`,
            detail: `attempts=${result.attempts}｜circuit=${result.circuit}`,
          })
          if (result.error_code === 'circuit_open') break
        }

        const opened = results.some((item) => item.error_code === 'circuit_open')
        const allOk = results.every((item) => item.ok)
        const expected = fail ? opened : allOk
        if (fail && !opened) {
          emit({ at: now(), label: '还没到阈值', detail: `熔断阈值 3 次，把 times 调到 3 以上再看` })
        }
        return {
          ok: expected,
          durationMs: performance.now() - started,
          data: { results },
          error: expected ? undefined : fail ? '连投后熔断仍未打开' : '有投递失败',
          errorCode: expected ? undefined : fail ? 'circuit_not_opened' : 'channel_error',
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /**
   * 已装插件列表。无副作用，可以反复点。
   */
  'plugins.list': {
    label: '已装插件',
    apiModule: 'src/api/plugins.ts · pluginsApi.list',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({ at: now(), label: 'pluginsApi.list()' })
      try {
        const data = await pluginsApi.list()
        if (!data.loaded.length) {
          emit({ at: now(), label: '还没装任何插件', detail: '用「装插件」面板试一下' })
        }
        for (const item of data.loaded) {
          emit({
            at: now(),
            label: item.module_id,
            detail: `${item.package} · 工具 ${item.tools.join('、') || '（无）'}`,
          })
        }
        if (data.samples.length) {
          emit({ at: now(), label: '可试装示例', detail: data.samples.join('、') })
        }
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /**
   * 真实装配一个插件。**失败也返回 200**——插件不合格是可预期结果，
   * 所以这里把 `stage` / `reason` / `remedy` 三件都摊出来。
   */
  'plugins.load': {
    label: '装插件',
    apiModule: 'src/api/plugins.ts · pluginsApi.load',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const packageName = String(input.package ?? '').trim()
      if (!packageName) {
        emit({ at: now(), label: '参数缺失', detail: 'package 不能为空' })
        return { ok: false, durationMs: 0, error: 'package 不能为空', errorCode: 'HTTP_400' }
      }
      emit({ at: now(), label: 'pluginsApi.load()', detail: `package=${packageName}` })
      try {
        const data = await pluginsApi.load(packageName)
        if (data.ok) {
          emit({
            at: now(),
            label: `装上 ${data.module_id}`,
            detail: `${data.tools.join('、') || '（无工具）'} · ${data.duration_ms} ms`,
          })
        } else {
          emit({ at: now(), label: `拒载 · ${data.stage ?? 'unknown'}`, detail: data.reason })
          if (data.remedy) emit({ at: now(), label: '怎么改', detail: data.remedy })
        }
        return {
          ok: data.ok,
          durationMs: performance.now() - started,
          data,
          error: data.ok ? undefined : data.reason,
          errorCode: data.ok ? undefined : `PLUGIN_${data.stage ?? 'unknown'}`,
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'agentkit.recall': {
    label: '检索式注入',
    apiModule: 'src/api/agentkit.ts · agentkitApi.recall',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const query = String(input.query ?? '').trim()
      if (!query) {
        emit({ at: now(), label: '参数缺失', detail: 'query 不能为空' })
        return { ok: false, durationMs: 0, error: 'query 不能为空', errorCode: 'HTTP_400' }
      }
      const options = {
        query,
        turns: Number(input.turns ?? 6),
        top_k: Number(input.top_k ?? 3),
        min_score: Number(input.min_score ?? 0.2),
        keep_recent: Number(input.keep_recent ?? 2),
        max_chars: Number(input.max_chars ?? 600),
      }
      emit({
        at: now(),
        label: 'agentkitApi.recall()',
        detail: `query=${query} · top_k=${options.top_k} · 阈值 ${options.min_score} · 保留 ${options.keep_recent}`,
      })
      try {
        const data = await agentkitApi.recall(options)
        data.hits.forEach((hit) => {
          emit({
            at: now(),
            label: `#${hit.index} [${hit.role}] 相关度 ${hit.score}`,
            detail: hit.text.length > 60 ? `${hit.text.slice(0, 60)}…` : hit.text,
            data: hit,
          })
        })
        emit({
          at: now(),
          label: data.injected ? `注入 ${data.injected} 条` : '没有注入',
          detail: `${data.note}（扫描 ${data.scanned} 条）`,
        })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'agentkit.replay': {
    label: '执行重放（模型 tape）',
    apiModule: 'src/api/agentkit.ts · agentkitApi.replay / tapes',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const text = String(input.message ?? '').trim()
      const action = String(input.action ?? 'compare').trim().toLowerCase()
      if (!text) {
        emit({ at: now(), label: '参数缺失', detail: 'message 不能为空' })
        return { ok: false, durationMs: 0, error: 'message 不能为空', errorCode: 'HTTP_400' }
      }

      // tapes 不进 /agent/replay 的 action：它读的是文件，不是跑一次调用。
      // 但它必须在同一个 preset 里，否则「录完了能看见落盘结果」就没有面板入口。
      if (action === 'tapes') {
        emit({ at: now(), label: 'agentkitApi.tapes()', detail: '读 tape 文件' })
        try {
          const data = await agentkitApi.tapes()
          data.tapes.forEach((tape) => {
            emit({
              at: now(),
              label: `key ${tape.key.slice(0, 8)}… · ${tape.chunks} 片`,
              detail: tape.text.length > 60 ? `${tape.text.slice(0, 60)}…` : tape.text,
              data: tape,
            })
          })
          emit({
            at: now(),
            label: `共 ${data.count} 条 tape`,
            detail: `${data.sorted_by_key ? '按 key 排序 ✓' : '未按 key 排序 ✗'} · schema v${data.schema_version} · ${data.path}`,
          })
          return { ok: true, durationMs: performance.now() - started, data }
        } catch (error) {
          const message = error instanceof Error ? error.message : String(error)
          emit({ at: now(), label: '调用失败', detail: message })
          return {
            ok: false,
            durationMs: performance.now() - started,
            error: message,
            errorCode: extractErrorCode(error),
          }
        }
      }

      emit({
        at: now(),
        label: 'agentkitApi.replay()',
        detail: `action=${action} · message=${text.slice(0, 40)}`,
      })
      try {
        const data = await agentkitApi.replay({ message: text, action })
        data.steps.forEach((step) => {
          if (step.action === 'record') {
            emit({
              at: now(),
              label: `record · 写入 tape（${step.chunks ?? 0} 片）`,
              detail: `key=${step.key ?? ''} · 打了 1 次真实模型 · ${step.text ?? ''}`,
              data: step,
            })
            return
          }
          if (step.action === 'play') {
            emit({
              at: now(),
              label: step.matches_tape ? 'play · 与 tape 逐字节一致 ✓' : 'play · 与 tape 不一致 ✗',
              detail: `hits=${step.stats.hits} · recorded=${step.stats.recorded}（回放不该再录）`,
              data: step,
            })
            return
          }
          emit({
            at: now(),
            label: step.rejected ? 'miss · 已按预期拒绝 ✓' : 'miss · 没有报错 ✗',
            detail: step.error ?? step.note,
            data: step,
          })
        })
        emit({
          at: now(),
          label: `store ${data.store.tapes} 条 · ${data.store.size_bytes} B`,
          detail: data.store.path,
        })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'agentkit.replay-sequence': {
    label: '工具调用序列对比（执行重放 A 层）',
    apiModule: 'src/api/agentkit.ts · agentkitApi.replaySequence',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const scenario = String(input.scenario ?? 'extra').trim() || 'extra'
      emit({
        at: now(),
        label: 'agentkitApi.replaySequence()',
        detail: `scenario=${scenario}`,
      })
      try {
        const data = await agentkitApi.replaySequence({ scenario })
        emit({
          at: now(),
          label: data.match ? '结论：序列一致 ✓' : '结论：序列有分歧 ✗',
          detail: `基准 ${data.base_len} 次 · 实际 ${data.actual_len} 次`,
        })
        const diff = data.first_divergence
        if (diff) {
          emit({
            at: now(),
            label: `首个分歧 @${diff.index} · ${diff.kind}`,
            detail: `${diff.expected ? diff.expected.name : '（无）'} → ${diff.actual ? diff.actual.name : '（无）'}`,
            data: diff,
          })
          diff.argument_diffs.forEach((item) => {
            emit({
              at: now(),
              label: `${item.path} · ${item.kind}`,
              detail: `${JSON.stringify(item.expected)} → ${JSON.stringify(item.actual)}`,
              data: item,
            })
          })
          if (diff.truncated) {
            emit({
              at: now(),
              label: '参数差异已截断',
              detail: '超过上限，只列了前若干条（不会假装完整）',
            })
          }
        }
        const names = (steps: { name: string }[]) =>
          steps.map((step) => step.name).join(' → ') || '（无调用）'
        emit({ at: now(), label: `基准：${names(data.base)}`, data: data.base })
        emit({ at: now(), label: `实际：${names(data.actual)}`, data: data.actual })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'modules.chat': {
    label: '会话与消息（只追加 + 游标翻页）',
    apiModule: 'src/api/chat.ts · chatApi.create / turn / messages',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const text = String(input.text ?? '').trim() || '把发布顺序讲一遍'

      emit({ at: now(), label: 'chatApi.create()', detail: '建一个会话（seq=0）' })
      try {
        const conversation = await chatApi.create('试验台会话')
        emit({
          at: now(),
          label: `会话 ${conversation.id.slice(0, 16)}…`,
          detail: `归属 ${conversation.tenant_id}/${conversation.owner_id} · seq=${conversation.seq}`,
          data: conversation,
        })

        emit({ at: now(), label: 'chatApi.turn()', detail: `text=${text}` })
        const turn = await chatApi.turn(conversation.id, text)
        turn.events.forEach((event) => {
          // text_delta 逐片刷屏，折叠掉；其余事件一条一条列
          if (event.kind === 'agent_event' && event.agent_event?.type === 'text_delta') return
          const detail =
            event.kind === 'agent_event'
              ? `${event.agent_event?.type} · 第 ${event.agent_event?.step} 轮`
              : event.message
                ? `#${event.message.seq} ${event.message.role}：${event.message.text.slice(0, 40)}`
                : (event.reason ?? '')
          emit({ at: now(), label: event.kind, detail, data: event })
        })
        emit({
          at: now(),
          label: `落库 ${turn.page.messages.length} 条`,
          detail: turn.page.messages.map((m) => `#${m.seq} ${m.role}`).join(' · '),
        })

        // limit=1 分两次翻：把「游标是上一页最后一条的 seq」直接摆出来
        const first = await chatApi.messages(conversation.id, 0, 1)
        emit({
          at: now(),
          label: '第 1 页（after_seq=0, limit=1）',
          detail: `#${first.messages[0]?.seq ?? '-'} ${first.messages[0]?.role ?? '-'} · next_after=${first.next_after} · has_more=${first.has_more}`,
          data: first,
        })
        const second = await chatApi.messages(conversation.id, first.next_after, 1)
        emit({
          at: now(),
          label: `第 2 页（after_seq=${first.next_after}）`,
          detail: second.messages.length
            ? `#${second.messages[0].seq} ${second.messages[0].role} · has_more=${second.has_more}`
            : '没有更多了（游标走到底）',
          data: second,
        })

        return { ok: true, durationMs: performance.now() - started, data: turn }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'agentkit.agent-run': {
    label: '单 Agent 运行（ReAct 循环）',
    apiModule: 'src/api/agentkit.ts · agentkitApi.run',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const text = String(input.text ?? '').trim() || '现在几点？'
      const rawSteps = String(input.max_steps ?? '').trim()
      const maxSteps = rawSteps ? Number(rawSteps) : undefined

      emit({
        at: now(),
        label: 'agentkitApi.run()',
        detail: `text=${text}${maxSteps ? ` · max_steps=${maxSteps}` : ' · 默认预算'}`,
      })
      try {
        const report = await agentkitApi.run({ text, maxSteps })
        let deltas = 0
        report.events.forEach((event) => {
          // text_delta 逐片刷屏（一次 5 条），折叠成一条计数就好
          if (event.type === 'text_delta') {
            deltas += 1
            return
          }
          const tool = report.tools[0]
          const detail =
            event.type === 'tool_result' && tool
              ? `${tool.ok ? 'ok' : '失败'}：${String(tool.value ?? tool.error).slice(0, 50)}`
              : event.tool_name
                ? `${event.tool_name}(${JSON.stringify(event.tool_arguments ?? {})})`
                : event.text.slice(0, 60)
          emit({
            at: now(),
            label: `第 ${event.step} 轮 · ${event.type}${event.tool_name ? ` · ${event.tool_name}` : ''}`,
            detail,
            data: event,
          })
        })
        const failed = report.tools.filter((tool) => !tool.ok).length
        emit({
          at: now(),
          label: `收敛：${report.steps} 轮`,
          detail: `工具 ${report.tools.length - failed}/${report.tools.length} 成功 · token ${report.usage.total}（入 ${report.usage.input} / 出 ${report.usage.output}）· text_delta ${deltas} 片`,
          data: report,
        })
        return { ok: true, durationMs: performance.now() - started, data: report }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'gateway.a2a': {
    label: 'A2A 智能体间协议（服务端）',
    apiModule: 'src/api/a2a.ts · a2aApi.card / demo',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const scenario = String(input.scenario ?? 'complete').trim() || 'complete'
      const text = String(input.text ?? '').trim() || '把发布顺序讲一遍'

      emit({ at: now(), label: 'a2aApi.card()', detail: '取能力声明' })
      try {
        const card = await a2aApi.card()
        emit({
          at: now(),
          label: `card（${card.name} v${card.version}）`,
          detail: `${card.skills.length} 个 skill · streaming=${String(card.capabilities.streaming)} · pushNotifications=${String(card.capabilities.pushNotifications)}`,
          data: card,
        })

        emit({
          at: now(),
          label: 'a2aApi.demo()',
          detail: `scenario=${scenario} · text=${text}`,
        })
        const report = await a2aApi.demo({ scenario, text })
        report.steps.forEach((step) => {
          if (step.error) {
            emit({
              at: now(),
              label: `${step.call} · 被拒绝 ✓`,
              detail: `${step.code ?? ''} ${step.error}`,
              data: step,
            })
            return
          }
          const task = step.task
          const artifact = task?.artifacts[0]?.parts.find((part) => part.kind === 'text')?.text
          emit({
            at: now(),
            label: `${step.call} · ${step.state ?? '?'}`,
            detail: artifact
              ? `产出 ${task?.artifacts.length ?? 0} 个 artifact：${artifact.slice(0, 60)}`
              : `task ${(task?.id ?? '').slice(0, 8)}…`,
            data: step,
          })
        })
        emit({ at: now(), label: `共 ${report.steps.length} 步`, detail: report.note })
        return { ok: true, durationMs: performance.now() - started, data: report }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'event.subscribe': {
    label: '事件订阅（真 SSE）',
    apiModule: 'src/api/events.ts · eventsApi.subscribe',
    hitsBackend: true,
    async run(input, emit, signal) {
      const started = performance.now()
      const topics = String(input.topics ?? 'domain.order').trim() || 'domain.order'
      const durationMs = Number(input.duration_ms ?? 3000)
      const rawLast = String(input.last_event_id ?? '').trim()
      const lastEventId = rawLast === '' ? null : Number(rawLast)
      if (lastEventId !== null && (!Number.isInteger(lastEventId) || lastEventId < 0)) {
        emit({ at: now(), label: '参数非法', detail: 'last_event_id 必须是 >= 0 的整数' })
        return {
          ok: false,
          durationMs: 0,
          error: 'last_event_id 必须是 >= 0 的整数',
          errorCode: 'HTTP_400',
        }
      }
      emit({
        at: now(),
        label: 'eventsApi.subscribe()',
        detail: `topics=${topics} · ${durationMs}ms${lastEventId === null ? '' : ` · 从 #${lastEventId} 之后`}`,
      })
      try {
        const frames = await eventsApi.subscribe({
          topics: topics
            .split(',')
            .map((item) => item.trim())
            .filter(Boolean),
          lastEventId,
          durationMs,
          signal,
          onFrame: (frame) => {
            const data = (frame.data ?? {}) as Record<string, unknown>
            emit({
              at: frame.at,
              label: frame.id
                ? `#${frame.id} · ${String(data.type ?? frame.event)}`
                : `event: ${frame.event}`,
              detail: JSON.stringify(data.payload ?? data),
              data: frame.data,
            })
          },
        })
        const gap = frames.length >= 2 ? frames[frames.length - 1].at - frames[0].at : 0
        const withId = frames.filter((frame) => frame.id !== null).length
        emit({
          at: now(),
          label: frames.length ? '订阅窗口结束' : '订阅窗口内没有事件',
          detail: `共 ${frames.length} 帧 · 带 id ${withId} 帧 · 首末间隔 ${gap}ms`,
        })
        return {
          ok: frames.length > 0,
          durationMs: performance.now() - started,
          data: {
            frames: frames.length,
            with_id: withId,
            first_id: frames[0]?.id ?? null,
            last_id: frames[frames.length - 1]?.id ?? null,
            gap_ms: gap,
          },
          error: frames.length
            ? undefined
            : '订阅窗口内没有收到任何事件：先点「事件发布」造一条，或换个 topic 前缀',
          errorCode: frames.length ? undefined : 'NO_EVENT',
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        const aborted = error instanceof Error && error.name === 'AbortError'
        emit({ at: now(), label: aborted ? '已中止' : '订阅失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: aborted ? 'ABORTED' : extractErrorCode(error),
        }
      }
    },
  },

  'event.publish': {
    label: '事件发布（造数）',
    apiModule: 'src/api/events.ts · eventsApi.publish',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const topic = String(input.topic ?? 'domain.order.created').trim()
      const raw = String(input.payload ?? '').trim()
      let payload: Record<string, unknown> = {}
      if (raw) {
        try {
          const parsed: unknown = JSON.parse(raw)
          if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
            throw new Error('payload 必须是 JSON 对象')
          }
          payload = parsed as Record<string, unknown>
        } catch (error) {
          const message = error instanceof Error ? error.message : String(error)
          emit({ at: now(), label: '参数非法', detail: `payload 解析失败：${message}` })
          return { ok: false, durationMs: 0, error: `payload 解析失败：${message}`, errorCode: 'HTTP_400' }
        }
      }
      if (!topic) {
        emit({ at: now(), label: '参数缺失', detail: 'topic 不能为空' })
        return { ok: false, durationMs: 0, error: 'topic 不能为空', errorCode: 'HTTP_400' }
      }
      emit({ at: now(), label: 'eventsApi.publish()', detail: `topic=${topic}` })
      try {
        const data = await eventsApi.publish({ topic, payload })
        emit({
          at: now(),
          label: '已入总线',
          detail: `id=${data.event_id} · offset=${data.offset} · replay=${data.replay}`,
        })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '发布失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'event.stats': {
    label: '网关统计',
    apiModule: 'src/api/events.ts · eventsApi.stats',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({ at: now(), label: 'eventsApi.stats()', detail: '读订阅者数与投递/丢弃计数' })
      try {
        const data = await eventsApi.stats()
        emit({
          at: now(),
          label: '网关状态',
          detail:
            `订阅者 ${data.subscribers} · 已投递 ${data.delivered} · ` +
            `丢弃 ${data.dropped} · 断开 ${data.overflowed} · 拒绝 ${data.rejected} · ` +
            `replay=${data.replay}`,
        })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },
  'middleware.chain': {
    label: '链装配与执行序',
    apiModule: 'src/api/middleware.ts · middlewareApi.chain',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({ at: now(), label: 'middlewareApi.chain()', detail: '读 demo 真实装出来的链' })
      try {
        const { data } = await middlewareApi.chain()
        emit({ at: now(), label: 'declared（架构声明的 10 层）', detail: data.declared.join(' → ') })
        emit({ at: now(), label: 'layers（本宿主真装了）', detail: data.layers.join(' → ') })
        emit({ at: now(), label: 'order（实际执行顺序）', detail: data.order.join(' → ') })

        const outermost = data.order[0]
        if (outermost === 'unified_response') {
          emit({
            at: now(),
            label: '顺序正确',
            detail: 'unified_response 在最外层——外层中间件自己发出的 401/429 也会被包住',
          })
        } else {
          emit({
            at: now(),
            label: '顺序可疑',
            detail: `最外层是 ${outermost ?? '（空）'}；统一响应排在内层就包不住外层错误`,
          })
        }

        const missing = data.declared.filter((layer) => !data.layers.includes(layer))
        if (missing.length) {
          emit({
            at: now(),
            label: '未装配的槽位',
            detail: `${missing.join(', ')} —— 槽位存在不代表装了就一定好，只是这里没装`,
          })
        }
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'middleware.unified': {
    label: '统一响应体',
    apiModule: 'src/api/middleware.ts · middlewareApi.unified',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({
        at: now(),
        label: 'middlewareApi.unified()',
        detail: '业务返回被中间件包成 {code,message,data,trace_id}',
      })
      try {
        const { data, traceId } = await middlewareApi.unified()
        emit({ at: now(), label: `code=${data.code} message=${data.message}` })
        emit({ at: now(), label: 'data（业务原本的返回）', data: data.data })
        emit({ at: now(), label: 'body.trace_id', detail: data.trace_id })
        emit({ at: now(), label: 'x-trace-id（响应头）', detail: traceId || '（缺失）' })
        const consistent = Boolean(traceId) && traceId === data.trace_id
        emit({
          at: now(),
          label: consistent ? 'body 与响应头一致' : 'body 与响应头不一致',
          detail: consistent
            ? '两处都能 grep 到同一个 id，排障时不用猜哪份是权威'
            : '头里没有 trace id，或与 body 不同——回显环节有问题',
        })
        return { ok: consistent, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'middleware.idempotent': {
    label: '幂等：同键两次',
    apiModule: 'src/api/middleware.ts · middlewareApi.idempotent',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const provided = String(input.key ?? '').trim()
      const key = provided || `panel-${Date.now()}`
      emit({
        at: now(),
        label: '第一次（真执行）',
        detail: `idempotency-key: ${key}${provided ? '' : '（本次随机生成，填固定值可复现重放）'}`,
      })
      try {
        const first = await middlewareApi.idempotent(key)
        emit({
          at: now(),
          label: `serial=${first.data.data.serial} replayed=${first.replayed}`,
          data: first.data,
        })

        emit({ at: now(), label: '第二次（同键）', detail: '应当重放：serial 不变，业务不再执行' })
        const second = await middlewareApi.idempotent(key)
        emit({
          at: now(),
          label: `serial=${second.data.data.serial} replayed=${second.replayed}`,
          data: second.data,
        })

        const sameSerial = first.data.data.serial === second.data.data.serial
        if (sameSerial && second.replayed) {
          emit({
            at: now(),
            label: '幂等生效',
            detail: 'serial 相同且第二次带 x-idempotent-replay —— 业务只执行了一次',
          })
        } else if (!sameSerial) {
          emit({
            at: now(),
            label: '幂等失效',
            detail: 'serial 变了：业务被执行了两次，这正是幂等层要防的事',
          })
        } else {
          emit({
            at: now(),
            label: '可疑',
            detail: 'serial 相同但没看到重放标记，可能命中了别的路径',
          })
        }

        return {
          ok: sameSerial && second.replayed,
          durationMs: performance.now() - started,
          data: { key, first: first.data, second: second.data },
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'kernel.metrics': {
    label: '指标聚合与埋点钩子',
    apiModule: 'src/api/observability.ts · metricsApi',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const name = String(input.name ?? '').trim() || 'llm_tokens'
      const value = Number(input.value ?? 128)
      try {
        const before = await metricsApi.state()
        emit({
          at: now(),
          label: '默认状态',
          detail: before.enabled
            ? '钩子已挂（上一个面板留下的状态）'
            : '未设钩子 → enabled=false，热路径连聚合字典都不建',
        })

        const off = await metricsApi.state()
        emit({
          at: now(),
          label: '未设钩子时记账吗',
          detail: `samples=${off.samples.length}（应为 0——零开销的兑现方式）`,
        })

        await metricsApi.setHook(true)
        const first = await metricsApi.record(name, value)
        const second = await metricsApi.record(name, value)
        const sample = second.samples.find(
          (item) => item.name === name && item.kind === 'counter',
        )
        emit({
          at: now(),
          label: '挂上钩子后累加',
          detail: `2 × ${value} → ${sample ? sample.value : '（没找到样本）'}`,
        })
        emit({
          at: now(),
          label: '标准名表',
          detail: `共 ${second.standard.length} 个标准名；标签基数超限会归入 other`,
        })

        await metricsApi.setHook(false)
        const after = await metricsApi.record(name, value)
        const grew =
          after.samples.find((item) => item.name === name && item.kind === 'counter')
            ?.value ?? 0
        const frozen = grew === (first.samples.find((item) => item.name === name)?.value ?? 0)
        emit({
          at: now(),
          label: frozen ? '关掉之后不再增长 ✓' : '关掉后仍在增长 ✗',
          detail: `enabled=${after.enabled} · dropped=${after.dropped}`,
        })

        return {
          ok: !off.enabled && off.samples.length === 0 && frozen,
          durationMs: performance.now() - started,
          data: { before, off, after },
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'kernel.audit': {
    label: '审计事件契约',
    apiModule: 'src/api/observability.ts · auditApi',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const action = String(input.action ?? '').trim() || 'authz.denied'
      const outcome = String(input.outcome ?? '').trim() || 'deny'
      try {
        const before = await auditApi.state()
        emit({
          at: now(),
          label: '必发触发点清单',
          detail: `${before.required.length} 项：${before.required
            .slice(0, 4)
            .map((item) => item.action)
            .join(' / ')} …`,
        })

        const sent = await auditApi.emit(action, outcome)
        const event = sent.event
        emit({
          at: now(),
          label: '发出的事件',
          detail: `${event.action} · ${event.outcome} · actor=${event.actor.subject_id} · resource=${event.resource.type}/${event.resource.id}`,
        })

        const leaked = JSON.stringify(event.extra)
        const leakedToken =
          leaked.includes('sk-demo') || Object.keys(event.extra).includes('access_token')
        emit({
          at: now(),
          label: leakedToken ? '敏感键泄漏 ✗' : '敏感键已丢弃 ✓',
          detail: leakedToken
            ? `extra 里出现了 access_token：${leaked}`
            : `extra=${leaked || '{}'}（credential_id 这类引用键会保留）`,
        })

        const after = await auditApi.state()
        emit({
          at: now(),
          label: '最近事件与丢弃计数',
          detail: `recent=${after.recent.length} · dropped=${after.dropped}`,
        })

        return {
          ok: !leakedToken && after.recent.length >= 1,
          durationMs: performance.now() - started,
          data: { before, event: after.recent[after.recent.length - 1], after },
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /**
   * 细粒度权限：三段连跑。
   *
   * 1. 读角色 → 看「实际拿到的 capability」（继承链已展开，不用自己算）；
   * 2. 判一个**有**权限的动作 → allow；
   * 3. 判一个**没有**权限的动作 → deny，且理由里只有 capability、不含资源 id
   *    （403 不能变成存在性探测接口）；
   * 4. 试着给自己提权 → 403。这一步是防呆演示：没有 `user:*` 就改不了分配。
   */
  'kernel.rbac': {
    label: '细粒度权限（RBAC / ABAC）',
    apiModule: 'src/api/rbac.ts · rbacApi',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      try {
        const state = await rbacApi.state()
        emit({
          at: now(),
          label: '当前主体',
          detail: `${state.subject}@${state.tenant} · 角色 ${state.subject_roles.join(',') || '无'} · capability ${
            state.subject_capabilities.join(', ') || '无'
          }`,
        })

        const allowed = await rbacApi.check({ resource: 'doc', verb: 'read' })
        emit({
          at: now(),
          label: '读文档（角色允许）',
          detail: `${allowed.effect} · ${allowed.reason_code} · 策略层 ${allowed.policy_effect}`,
        })

        const denied = await rbacApi.check({
          resource: 'doc',
          verb: 'write',
          owner: state.subject,
        })
        emit({
          at: now(),
          label: '写文档（角色不允许）',
          detail: `${denied.effect} · ${denied.reason_code} · 理由=${denied.reason}（只有 capability，没有资源 id）`,
        })

        let escalate = '未执行'
        try {
          await rbacApi.assign(state.subject, ['admin'])
          escalate = '意外成功 ✗（说明没有校验 user:*）'
        } catch (error) {
          const code = extractErrorCode(error) ?? 'unknown'
          escalate =
            code === 'insufficient_capability'
              ? `403 ${code} ✓（不能给自己提权）`
              : `${code}（非预期错误）`
        }
        emit({ at: now(), label: '尝试自我提权', detail: escalate })

        return {
          ok: allowed.effect === 'allow' && denied.effect === 'deny',
          durationMs: performance.now() - started,
          data: { state, allowed, denied, escalate },
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /**
   * 记忆自动抽取：幂等 → 覆盖 → 失败不拖垮。
   *
   * 四步缺一不可：只看"抽出来了"证明不了幂等；只看"覆盖了"证明不了旧值还在；
   * 不演一次模型失败，就不知道这条链路到底会不会把异常甩给对话主链路。
   */
  'memory.extract': {
    label: '记忆自动抽取',
    apiModule: 'src/api/memory.ts · memoryApi.extract',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      const turns = ['我在上海', '项目用 pytest -q']
      const fact = { key: 'user.timezone', value: 'Asia/Shanghai', confidence: 0.9 }
      try {
        emit({ at: now(), label: '第一次抽取', detail: `模型抽到 ${fact.key}=${fact.value}` })
        const first = await memoryApi.extract({ turns, facts: [fact] })
        emit({
          at: now(),
          label: '结果',
          detail: `written=${first.written.join(',') || '无'} · version=${
            first.items[0]?.version ?? '?'
          }`,
        })

        emit({ at: now(), label: '同一句话再抽一次', detail: '期望幂等：不新增、不抬版本' })
        const again = await memoryApi.extract({ turns, facts: [fact] })
        emit({
          at: now(),
          label: '结果',
          detail: `skipped=${again.skipped} · version=${again.items[0]?.version ?? '?'}（应仍为 1）`,
        })

        emit({ at: now(), label: '改口：换成 UTC', detail: '期望覆盖并保留 superseded 链' })
        const changed = await memoryApi.extract({
          turns: ['改用 UTC'],
          facts: [{ key: 'user.timezone', value: 'UTC' }],
        })
        const item = changed.items[0]
        emit({
          at: now(),
          label: '结果',
          detail: `version=${item?.version ?? '?'} · superseded=${
            item?.superseded.length ?? 0
          } 条（旧值 ${item?.superseded[0]?.value ?? '—'} 未物理删）`,
        })

        emit({ at: now(), label: '模型故意挂掉', detail: '期望 HTTP 200 + dropped 增长' })
        const failed = await memoryApi.extract({
          turns: ['随便说点什么'],
          facts: [{ key: 'k', value: 'v' }],
          fail: true,
        })
        emit({
          at: now(),
          label: '结果',
          detail: `ok=${failed.ok} · dropped=${failed.stats.dropped} · 错误=${failed.stats.last_error}`,
        })

        const ok =
          first.items[0]?.version === 1 &&
          again.items[0]?.version === 1 &&
          (item?.superseded.length ?? 0) === 1 &&
          failed.ok === false &&
          failed.stats.dropped >= 1

        return {
          ok,
          durationMs: performance.now() - started,
          data: { first, again, changed, failed },
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /**
   * 上下文组装：宽松预算 → 一条不丢；收紧预算 → 只丢 P2/P3。
   *
   * 为什么要跑两次：只跑"装得下"的那次证明不了裁剪逻辑；只跑"装不下"的那次看不出
   * 「预算够时是否也偷偷丢了东西」。两次结果放在一起，才说明裁剪是按优先级来的。
   */
  'context.assemble': {
    label: '上下文组装（预算与台账）',
    apiModule: 'src/api/context.ts · contextApi.assemble',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      try {
        emit({ at: now(), label: '宽松预算 2000', detail: '期望一条不丢' })
        const roomy = await contextApi.assemble({
          budget: 2000,
          turns: 12,
          knowledge: 2,
          tools: 3,
        })
        emit({
          at: now(),
          label: '结果',
          detail: `${roomy.tokens}/${roomy.available} tok · dropped=${roomy.dropped.length} 层`,
        })

        emit({ at: now(), label: '收紧到 220', detail: '期望只丢 P2/P3，P0 一条不少' })
        const tight = await contextApi.assemble({
          budget: 220,
          turns: 12,
          knowledge: 2,
          tools: 3,
        })
        emit({
          at: now(),
          label: '结果',
          detail: `dropped=${tight.dropped.join(',') || '无'} · tokens=${tight.tokens}/${tight.available}`,
        })
        emit({
          at: now(),
          label: '台账',
          detail: tight.explain.split('\n').slice(1, 4).join(' | '),
        })

        emit({ at: now(), label: '把预算压到 P0 以下', detail: '期望 400 context_overflow，不是 500' })
        let overflowCode: string | undefined
        try {
          await contextApi.assemble({ budget: 50, reserve_output: 45 })
        } catch (error) {
          overflowCode = extractErrorCode(error)
        }
        emit({ at: now(), label: '结果', detail: `errorCode=${overflowCode ?? '未报错（异常）'}` })

        const p0Kept = !tight.dropped.some((name) => name === 'system' || name === 'user')
        const ok =
          roomy.dropped.length === 0 &&
          tight.tokens <= tight.available &&
          p0Kept &&
          tight.dropped.length > 0 &&
          overflowCode === 'HTTP_400'

        return {
          ok,
          durationMs: performance.now() - started,
          data: { roomy, tight, overflowCode },
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  /**
   * 事件 WS：补课 + 续推。
   *
   * 三步连着做才有说服力：先发一条 → 连上（连接即补课，说明有 store）；
   * 再发一条并**从上一个 seq 续推**（不重复、不丢）。只演示"能收到"的话，
   * 断线重连到底会不会重读，面板上根本看不出来——而那才是 WS 最容易出错的地方。
   */
  'event.ws': {
    label: '事件 WS 推送（补课 + 续推）',
    apiModule: 'src/api/wsEvents.ts · collectEvents',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      const topic = 'domain.demo'
      try {
        emit({ at: now(), label: '先发一条事件', detail: topic })
        const first = await eventsApi.publish({ topic, payload: { at: Date.now() } })
        emit({ at: now(), label: '已发布', detail: `offset=${first.offset}` })

        emit({ at: now(), label: '连 WS（连接即补课）', detail: `topics=${topic}` })
        const session = await collectEvents({ topics: topic, count: 1, timeoutMs: 3000 })
        const hello = session.frames.find((frame) => frame.type === 'hello')
        const events = session.frames.filter((frame) => frame.type === 'event')
        emit({
          at: now(),
          label: 'hello',
          detail: `replay=${hello?.replay ?? '?'} cursor=${hello?.cursor ?? '?'}（WS 没有响应头，只能靠首帧说）`,
        })
        emit({
          at: now(),
          label: '收到事件',
          detail: events.map((frame) => `seq=${frame.seq}`).join(', ') || '无（超时）',
        })

        const lastSeq = events.length ? (events[events.length - 1].seq ?? 0) : 0
        emit({ at: now(), label: '再发一条后从上一 seq 续推', detail: `resume_from=${lastSeq}` })
        const second = await eventsApi.publish({ topic, payload: { at: Date.now() } })
        const resumed = await collectEvents({
          topics: topic,
          resumeFrom: lastSeq,
          count: 1,
          timeoutMs: 3000,
        })
        const resumedEvents = resumed.frames.filter((frame) => frame.type === 'event')
        emit({
          at: now(),
          label: '续推结果',
          detail:
            resumedEvents.map((frame) => `seq=${frame.seq}`).join(', ') ||
            `无（closeCode=${resumed.closeCode ?? '—'}）`,
        })

        const noRepeat = resumedEvents.every((frame) => (frame.seq ?? 0) > lastSeq)
        return {
          ok: Boolean(hello) && events.length >= 1 && noRepeat,
          durationMs: performance.now() - started,
          data: { first, second, frames: session.frames, resumed: resumed.frames },
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  // ---------------------------------------------------------- 三项纯库能力
  'agentkit.structured': {
    label: '结构化输出（三级降级）',
    apiModule: 'src/api/library.ts · libraryApi.structured',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      try {
        emit({ at: now(), label: '合法输出', detail: 'ok 是布尔值，期望直接通过校验' })
        const good = await libraryApi.structured(false)
        emit({
          at: now(),
          label: '结果',
          detail: `ok=${good.ok} · via=${good.via} · repairs=${good.repairs}`,
        })

        emit({ at: now(), label: '非法输出', detail: 'ok 变成字符串，期望修复 1 次后仍失败' })
        const bad = await libraryApi.structured(true)
        emit({
          at: now(),
          label: '结果',
          detail: `ok=${bad.ok} · error=${bad.error_code} · ${(bad.errors ?? []).join(';')}`,
        })
        emit({ at: now(), label: '原文', detail: bad.text ?? '' })

        return {
          ok: good.ok && good.value?.ok === true && !bad.ok && bad.error_code === 'structured_output_invalid',
          durationMs: performance.now() - started,
          data: { good, bad },
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'model.cache': {
    label: '模型响应缓存（命中与跳过）',
    apiModule: 'src/api/library.ts · libraryApi.cache',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      try {
        emit({ at: now(), label: '开启缓存', detail: '同一句话连问两次，期望第二次命中' })
        const on = await libraryApi.cache(true)
        emit({
          at: now(),
          label: '结果',
          detail: `hits=${on.hits} misses=${on.misses} same_text=${on.same_text}`,
        })

        emit({ at: now(), label: '关闭缓存', detail: '期望两次都未命中，skip_reasons 记 disabled' })
        const off = await libraryApi.cache(false)
        emit({
          at: now(),
          label: '结果',
          detail: `hits=${off.hits} skips=${JSON.stringify(off.skip_reasons)}`,
        })

        return {
          ok: on.hits === 1 && on.misses === 1 && on.same_text && off.hits === 0,
          durationMs: performance.now() - started,
          data: { on, off },
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'knowledge.parsers': {
    label: '知识库文档解析（文本 + 定位）',
    apiModule: 'src/api/library.ts · libraryApi.parse',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      try {
        emit({ at: now(), label: '解析 Markdown', detail: '期望分块且每块带 locator' })
        const md = await libraryApi.parse('guide.md')
        emit({
          at: now(),
          label: '结果',
          detail: `parser=${md.parser} · ${md.blocks?.length ?? 0} 块 · 首块 locator=${JSON.stringify(md.blocks?.[0]?.locator ?? {})}`,
        })

        emit({ at: now(), label: '未知扩展名', detail: '期望 unsupported_format，不静默当纯文本读' })
        const bad = await libraryApi.parse('x.unknown')
        emit({
          at: now(),
          label: '结果',
          detail: `ok=${bad.ok} · error=${bad.error_code}`,
        })

        return {
          ok: md.ok === true && (md.blocks?.length ?? 0) > 0 && !bad.ok && bad.error_code === 'unsupported_format',
          durationMs: performance.now() - started,
          data: { md, bad },
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'sandbox.egress': {
    label: '出口策略判定',
    apiModule: 'src/api/sandbox.ts · sandboxApi.egress',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({
        at: now(),
        label: 'sandboxApi.egress()',
        detail: '白名单混了「精确域名+端口 / 子域通配 / CIDR」，看哪种写法生效',
      })
      try {
        const data = await sandboxApi.egress()
        const allowed = data.checked.filter((item) => item.allowed)
        const denied = data.checked.filter((item) => !item.allowed)
        emit({
          at: now(),
          label: '判定完成',
          detail: `${data.checked.length} 个目标：${allowed.length} 放行 / ${denied.length} 拒绝`,
          data: data.checked,
        })
        emit({
          at: now(),
          label: '空策略探针',
          detail: `deny_all 对 api.openai.com:443 → ${data.deny_all_probe.allowed}（必须为 false）`,
        })
        const leaked = data.deny_all_probe.allowed
        return {
          ok: !leaked,
          durationMs: performance.now() - started,
          data,
          error: leaked ? '空策略竟然放行了——fail-closed 被破坏' : undefined,
          errorCode: leaked ? 'egress_not_fail_closed' : undefined,
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'knowledge.embedding': {
    label: '词面 vs 语义',
    apiModule: 'src/api/knowledge.ts · knowledgeApi.embedding',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({ at: now(), label: 'knowledgeApi.embedding()', detail: '两批文本进零依赖实现，算两两余弦' })
      try {
        const data = await knowledgeApi.embedding()
        const maxCosine = Math.max(...data.hashing.pairs.map((pair) => pair.cosine))
        emit({
          at: now(),
          label: '零依赖实现',
          detail: `${data.hashing.impl} dim=${data.hashing.dim} is_semantic=${data.hashing.is_semantic}、最高余弦 ${maxCosine}`,
          data: data.hashing.pairs,
        })
        emit({
          at: now(),
          label: '语义实现的两条坑',
          detail: data.openai_compat.probes
            .map((probe) => `${probe.case} → ${probe.ok ? '未报错' : '已拦住'}`)
            .join('；'),
          data: data.openai_compat.probes,
        })
        // 全为 0 正是本项要展示的结论：词面实现看不到同义改写
        const allZero = maxCosine === 0
        return {
          ok: true,
          durationMs: performance.now() - started,
          data,
          error: allZero ? undefined : undefined,
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'knowledge.hybrid': {
    label: '两路召回 + RRF',
    apiModule: 'src/api/knowledge.ts · knowledgeApi.hybrid',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const query = String(input.query ?? '模型网关限流').trim() || '模型网关限流'
      emit({ at: now(), label: 'knowledgeApi.hybrid()', detail: `查询「${query}」` })
      try {
        const data = await knowledgeApi.hybrid(query)
        emit({
          at: now(),
          label: '关键词路（BM25）',
          detail:
            data.keyword_channel.rank.length === 0
              ? '一个都没命中（纯词面查询）'
              : data.keyword_channel.rank
                  .map((item) => `${item.id}:${item.score}`)
                  .join(' / '),
        })
        emit({
          at: now(),
          label: '向量路（余弦）',
          detail: data.vector_channel.rank
            .map((item) => `${item.id}:${item.cosine}`)
            .join(' / '),
        })
        emit({
          at: now(),
          label: 'RRF 融合后',
          detail: `${data.fused.map((item) => item.id).join(' > ')}，名次${data.order_changed ? '变了' : '没变'}`,
          data: data.fused,
        })
        return { ok: true, durationMs: performance.now() - started, data }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'memory.ttl': {
    label: 'TTL 全生命周期',
    apiModule: 'src/api/memory.ts · memoryApi.ttl',
    hitsBackend: true,
    async run(input, emit) {
      const started = performance.now()
      const ttl = Number(input.ttl ?? 1) || 1
      emit({
        at: now(),
        label: 'memoryApi.ttl()',
        detail: `写入一条 ttl=${ttl}s 的记忆，然后真的等到过期`,
      })
      try {
        const data = await memoryApi.ttl(ttl)
        emit({
          at: now(),
          label: '写入后立即读',
          detail: `visible=${data.visible_now}，items=${data.items_before}，过期时刻 ${data.expires_at}`,
        })
        emit({
          at: now(),
          label: `等完 ${data.waited_seconds}s 再读`,
          detail: `visible=${data.visible_after_expiry}，items=${data.items_after_expiry}（已不再返回）`,
        })
        emit({
          at: now(),
          label: 'purge_expired 之后',
          detail: `物理删除 ${data.purged} 条，items=${data.items_after_purge}`,
        })
        // 过期必须同时满足：读不到、items 不返回
        const expiredProperly = !data.visible_after_expiry && data.items_after_expiry === 0
        return {
          ok: expiredProperly,
          durationMs: performance.now() - started,
          data,
          error: expiredProperly ? undefined : '过期后仍能读到——TTL 没生效',
          errorCode: expiredProperly ? undefined : 'ttl_not_enforced',
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'agentkit.trace-sink': {
    label: '事件 → Span 树',
    apiModule: 'src/api/agentkit.ts · agentkitApi.traceSink',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({
        at: now(),
        label: 'agentkitApi.traceSink()',
        detail: '跑一次两节点图，TracingSink 订阅引擎事件',
      })
      try {
        const data = await agentkitApi.traceSink()
        const roots = data.spans.filter((span) => span.parent_span_id === null)
        const children = data.spans.length - roots.length
        emit({
          at: now(),
          label: 'span 树',
          detail: `${data.spans.length} 个 span：${roots.length} 根 / ${children} 子；执行路径 ${data.path.join(' > ')}`,
          data: data.spans,
        })
        emit({
          at: now(),
          label: '配对自检',
          detail: `open_spans=${data.open_spans} orphan_ends=${data.orphan_ends} closed=${data.closed_spans}`,
        })
        // open_spans 不为 0 说明有 start 没等到 end
        const balanced = data.open_spans === 0
        return {
          ok: balanced,
          durationMs: performance.now() - started,
          data,
          error: balanced ? undefined : '仍有未闭合 span——事件没发完',
          errorCode: balanced ? undefined : 'span_leak',
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'agentkit.engine-events': {
    label: '节点里发业务事件',
    apiModule: 'src/api/agentkit.ts · agentkitApi.engineEvents',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({
        at: now(),
        label: 'agentkitApi.engineEvents()',
        detail: '两节点图，节点里 emit 业务事件；再看无 sink / sink 故障 / 作用域复位',
      })
      try {
        const data = await agentkitApi.engineEvents()
        const types = data.business_events.map((item) => item.type)
        emit({
          at: now(),
          label: '业务事件',
          detail: `${types.length} 条：${types.join(' / ')}`,
          data: data.business_events,
        })
        emit({
          at: now(),
          label: 'emit 的返回值',
          detail: `有 sink=${data.offsets.join(', ')} · 同一张图没 sink=${data.without_sink_offsets.join(', ')} · 脱离作用域=${data.no_sink_offset}`,
        })
        emit({
          at: now(),
          label: '观察者故障与上下文复位',
          detail: `故障时 offset=${data.sink_failure.offset}、业务仍跑完=${data.sink_failure.survived} · 执行后 sink 已复位=${data.after_run_sink_is_none}`,
        })
        // 四条结论缺一不可：真发了、没 sink 不炸、故障不毁业务、作用域收干净
        const ok =
          types.length === 2 &&
          data.offsets.length === 2 &&
          data.offsets.every((offset) => offset > 0) &&
          data.without_sink_offsets.every((offset) => offset === -1) &&
          data.no_sink_offset === -1 &&
          data.sink_failure.offset === -1 &&
          data.sink_failure.survived &&
          data.after_run_sink_is_none
        return {
          ok,
          durationMs: performance.now() - started,
          data,
          error: ok ? undefined : '四条结论没有同时成立——看上面每一行说的是哪条',
          errorCode: ok ? undefined : 'emit_semantics',
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'agentkit.engine-async': {
    label: '异步节点与 AsyncEngine',
    apiModule: 'src/api/agentkit.ts · agentkitApi.engineAsync',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({
        at: now(),
        label: 'agentkitApi.engineAsync()',
        detail: '同一张图、同一个 async def 节点：AsyncEngine 跑一遍，同步 Engine 再跑一遍',
      })
      try {
        const data = await agentkitApi.engineAsync()
        const awaited = data.async.awaited_s[0] ?? 0
        emit({
          at: now(),
          label: 'AsyncEngine',
          detail: `status=${data.async.status} · 答案=${data.async.state.answer} · 节点里 await 了 ${awaited}s`,
        })
        emit({
          at: now(),
          label: '同步 Engine（同一张图）',
          detail: `status=${data.sync.status} · 答案=${data.sync.state.answer} · 算错了=${data.sync.silently_wrong}`,
        })
        emit({
          at: now(),
          label: '唯一的信号',
          detail: data.sync.warnings.length ? data.sync.warnings.join(' / ') : '（这次没捕获到警告，但结果已经不同）',
          data: data.sync.warnings,
        })
        // 两条结论：异步那轮真的 await 过；同步那轮不报错但结果不同
        const ok = awaited >= 0.05 && data.sync.silently_wrong
        return {
          ok,
          durationMs: performance.now() - started,
          data,
          error: ok ? undefined : '要么没真 await，要么同步引擎这次算对了——两样都不该发生',
          errorCode: ok ? undefined : 'async_engine_contract',
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'agentkit.engine-runtime': {
    label: '运行时上下文',
    apiModule: 'src/api/agentkit.ts · agentkitApi.engineRuntime',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({
        at: now(),
        label: 'agentkitApi.engineRuntime()',
        detail: '同一张图跑两遍：带 runtime 与不带 runtime；再看检查点里的键',
      })
      try {
        const data = await agentkitApi.engineRuntime()
        emit({
          at: now(),
          label: '带 runtime',
          detail: `db_present=${data.with_runtime.state.db_present} · 节点真查了 ${JSON.stringify(data.with_runtime.db_queries)}`,
        })
        emit({
          at: now(),
          label: '不带 runtime',
          detail: `db_present=${data.without_runtime.state.db_present} · 缺省是 None 而不是抛错`,
        })
        emit({
          at: now(),
          label: '检查点里的键',
          detail: `versions=${data.checkpoint.versions.join(',')} · state 键=${data.checkpoint.state_keys.join(', ')} · runtime 键=${data.checkpoint.runtime_keys_present.length ? data.checkpoint.runtime_keys_present.join(',') : '（无，正确）'}`,
        })
        // 两条结论：带 runtime 时真用了依赖；runtime 的键不在检查点里
        const ok =
          data.with_runtime.state.db_present === true &&
          data.with_runtime.db_queries.length > 0 &&
          data.without_runtime.state.db_present === false &&
          data.checkpoint.runtime_keys_present.length === 0
        return {
          ok,
          durationMs: performance.now() - started,
          data,
          error: ok ? undefined : 'runtime 没取到、或它的键进了检查点——两种都说明分层错了',
          errorCode: ok ? undefined : 'runtime_scope',
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'agentkit.engine-checkpoint': {
    label: '异步检查点存储',
    apiModule: 'src/api/agentkit.ts · agentkitApi.engineCheckpoint',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({
        at: now(),
        label: 'agentkitApi.engineCheckpoint()',
        detail: 'AsyncEngine + 异步 store：开着 node_checkpoints 跑一遍、关掉再跑一遍，最后传同步 store',
      })
      try {
        const data = await agentkitApi.engineCheckpoint()
        emit({
          at: now(),
          label: '写节点检查点',
          detail: `versions=${data.store.versions.join(', ')} · latest=${data.store.latest_version} · 表=${data.store.table}`,
        })
        emit({
          at: now(),
          label: '不写节点检查点',
          detail: `versions=${data.node_checkpoints_off.versions.length ? data.node_checkpoints_off.versions.join(', ') : '（空，默认不写）'}`,
        })
        emit({
          at: now(),
          label: '同步 store 传进 AsyncEngine',
          detail: data.sync_store_rejected ?? '没拦住——这是个缺陷',
        })
        // 三条结论：开了就按节点写、关了一个不写、同步 store 构造期被拒
        const ok =
          data.store.versions.length >= 1 &&
          data.node_checkpoints_off.versions.length === 0 &&
          data.sync_store_rejected !== null
        return {
          ok,
          durationMs: performance.now() - started,
          data,
          error: ok ? undefined : '版本记录或构造期拒绝不符合预期',
          errorCode: ok ? undefined : 'async_ckpt_contract',
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'model.fallback': {
    label: '多模型回退（主失败切备用）',
    apiModule: 'src/api/model.ts · modelApi.fallbackRun',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      try {
        emit({ at: now(), label: '主模型限流', detail: '带谓词：这类错误才换下一个候选' })
        const r = await modelApi.fallbackRun()
        emit({ at: now(), label: '实际调用序列', detail: r.calls.join(' → ') })
        emit({
          at: now(),
          label: '切换回调',
          detail: r.switches.map((s) => `第 ${s.index} 个 ${s.model_id}：${s.error}`).join('；') || '（没切换）',
        })
        emit({
          at: now(),
          label: '同一组合、不传谓词',
          detail: r.without_predicate.raised ?? '（没抛错——那就是回退了）',
        })
        return {
          ok:
            r.text === '备用模型答复' &&
            r.switches.length === 1 &&
            r.switches[0].model_id === 'vendor-a:big' &&
            r.calls.length === 3 &&
            r.candidates === 2 &&
            r.without_predicate.raised !== null &&
            r.without_predicate.calls.length === 1 &&
            r.capabilities_from_primary.supports_tools,
          durationMs: performance.now() - started,
          data: r,
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'model.idle-timeout': {
    label: '空闲超时与总超时（分得清是哪种）',
    apiModule: 'src/api/model.ts · modelApi.idleTimeoutRun',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      try {
        emit({ at: now(), label: '空闲卡住', detail: '第一片正常，第二片迟迟不来' })
        const r = await modelApi.idleTimeoutRun()
        emit({
          at: now(),
          label: '空闲超时结果',
          detail: `收到 ${r.idle.pieces} 片：${r.idle.error ?? '（没超时）'}`,
        })
        emit({
          at: now(),
          label: '总时长用尽结果',
          detail: `收到 ${r.total.pieces} 片：${r.total.error ?? '（没超时）'}`,
        })
        emit({
          at: now(),
          label: '构造期校验',
          detail: r.config_rejected ?? '（total < idle 竟被接受——配置校验丢了）',
        })
        return {
          ok:
            r.idle.error !== null &&
            r.total.error !== null &&
            r.idle.error.includes('没有新数据') &&
            r.total.error.includes('用尽') &&
            r.total.pieces > r.idle.pieces &&
            r.config_rejected !== null,
          durationMs: performance.now() - started,
          data: r,
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'model.reasoning': {
    label: '思考内容：不进正文、必须回传',
    apiModule: 'src/api/model.ts · modelApi.reasoningRun',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      try {
        emit({ at: now(), label: '流里带 reasoning_content', detail: '两片思考 + 一片正文' })
        const r = await modelApi.reasoningRun()
        emit({ at: now(), label: '正文', detail: r.text })
        emit({ at: now(), label: '思考内容', detail: r.reasoning ?? '（空 meta）' })
        emit({
          at: now(),
          label: '下一轮请求体里的 assistant 消息',
          detail: JSON.stringify(r.outbound_assistant_message),
        })
        return {
          ok:
            r.reasoning !== null &&
            r.text_contains_reasoning === false &&
            r.reasoning_echoed === true &&
            r.outbound_assistant_message['role'] === 'assistant',
          durationMs: performance.now() - started,
          data: r,
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'model.request-passthrough': {
    label: '私有参数透传（保留键不被覆盖）',
    apiModule: 'src/api/model.ts · modelApi.passthroughRun',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      try {
        emit({
          at: now(),
          label: '发请求',
          detail: '私有参数 + 试图覆盖 model/stream + 一个 None 值',
        })
        const r = await modelApi.passthroughRun()
        emit({ at: now(), label: '请求体顶层键', detail: r.payload_keys.join(', ') })
        emit({ at: now(), label: '私有参数原样', detail: JSON.stringify(r.passthrough) })
        emit({ at: now(), label: '保留键实际取值', detail: JSON.stringify(r.reserved_untouched) })
        return {
          ok:
            r.none_dropped === true &&
            r.reserved_untouched['model'] === 'demo-model' &&
            r.reserved_untouched['stream'] === true &&
            r.passthrough['enable_thinking'] === true &&
            r.passthrough['thinking_budget'] === 2048,
          durationMs: performance.now() - started,
          data: r,
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'model.name-normalization': {
    label: '工具名清洗与 base_url 规范化',
    apiModule: 'src/api/model.ts · modelApi.normalizationRun',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      try {
        emit({ at: now(), label: '清洗工具名', detail: '含中文、空格、64 字符超限、uuid 数字开头' })
        const r = await modelApi.normalizationRun()
        for (const item of r.tool_names) {
          emit({
            at: now(),
            label: '工具名',
            detail: `${item.id} → ${item.flattened}（${item.length} 字符）`,
          })
        }
        for (const item of r.base_urls) {
          emit({
            at: now(),
            label: 'base_url',
            detail: `${item.input} → ${item.output}`,
          })
        }
        return {
          ok:
            r.tool_names.every((item) => item.length <= r.max_name_length) &&
            r.tool_names[2].flattened === 'tool' &&
            r.base_urls[0].output === 'https://openrouter.ai/api/v1' &&
            r.provider_base_url === 'https://x/api/v1',
          durationMs: performance.now() - started,
          data: r,
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'agentkit.tool-tiering': {
    label: '工具分层下发',
    apiModule: 'src/api/agentkit.ts · agentkitApi.toolTiering',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({
        at: now(),
        label: 'agentkitApi.toolTiering()',
        detail: '六个真工具、两个常驻：看谁被降级、省了多少、再传一遍是否变形',
      })
      try {
        const data = await agentkitApi.toolTiering()
        emit({
          at: now(),
          label: '分层结果',
          detail: `常驻 ${data.resident_count} / 降级 ${data.deferred_count}：${data.deferred_names.join(', ')}`,
          data: data.tools,
        })
        emit({
          at: now(),
          label: '体积',
          detail: `${data.payload_chars.before} → ${data.payload_chars.after} 字符（省 ${data.saved_pct}%）· 幂等=${data.idempotent}`,
        })
        emit({
          at: now(),
          label: '激活后描述',
          detail: data.activated_description,
        })
        // 三条结论：真的降级了、省了体积、再传一遍不变形
        const ok =
          data.deferred_count > 0 &&
          data.payload_chars.after < data.payload_chars.before &&
          data.idempotent &&
          !data.activated_description.includes('需先查参数')
        return {
          ok,
          durationMs: performance.now() - started,
          data,
          error: ok ? undefined : '分层没生效、或再传一遍变形了——两种都说明分层不可靠',
          errorCode: ok ? undefined : 'tiering_contract',
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'agentkit.tool-from-schema': {
    label: '手写 Schema 工具',
    apiModule: 'src/api/agentkit.ts · agentkitApi.toolFromSchema',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({
        at: now(),
        label: 'agentkitApi.toolFromSchema()',
        detail: '裸 dict / dict[str,Any] / from_schema 三种情形并排',
      })
      try {
        const data = await agentkitApi.toolFromSchema()
        emit({
          at: now(),
          label: '裸 dict 注解',
          detail: data.from_function_bare_dict.raised ?? '没报错——这是个缺陷',
        })
        emit({
          at: now(),
          label: 'dict[str,Any] 推出来',
          detail: `模型只能看到字段：${data.from_function_typed_dict.visible_fields.join(', ') || '（无）'}`,
        })
        emit({
          at: now(),
          label: 'from_schema 接进来',
          detail: `模型看到字段：${data.from_schema.visible_fields.join(', ')}`,
        })
        emit({
          at: now(),
          label: 'ainvoke 拒绝缺必填',
          detail: data.invoke.bad_args.error ?? '没拦住——这是个缺陷',
        })
        // 三条：裸 dict 构造期报错、dict[str,Any] 看不到真字段、from_schema 字段完整
        const ok =
          data.from_function_bare_dict.raised !== null &&
          data.from_function_typed_dict.visible_fields.length <= 1 &&
          data.from_schema.visible_fields.length > 1 &&
          data.invoke.bad_args.ok === false
        return {
          ok,
          durationMs: performance.now() - started,
          data,
          error: ok ? undefined : '三种情形没有并排成立——看上面每一行说的是哪一种',
          errorCode: ok ? undefined : 'tool_schema_contract',
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'agentkit.tool-incremental': {
    label: '工具参数凑齐即产出',
    apiModule: 'src/api/agentkit.ts · agentkitApi.toolIncremental',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({
        at: now(),
        label: 'agentkitApi.toolIncremental()',
        detail: '真解析 SSE 分片流：第一个工具的参数分三片拼起来',
      })
      try {
        const data = await agentkitApi.toolIncremental()
        for (const call of data.tool_calls) {
          emit({
            at: now(),
            label: `工具 ${call.name} 已就绪`,
            detail: `参数 ${JSON.stringify(call.arguments)}——到这里已经能执行，不必等整个响应`,
          })
        }
        emit({
          at: now(),
          label: '它在流里的位置',
          detail: `chunk 顺序：${data.timeline.map((item) => item.kind).join(' > ')}`,
          data: data.timeline,
        })
        emit({
          at: now(),
          label: '产出时点',
          detail: `首个工具调用片在第 ${data.early.first_call_chunk_index} 个 chunk，tail 在第 ${data.early.tail_chunk_index} 个——流结束前就产出=${data.early.before_stream_end}`,
        })
        // 两条结论：两个调用都解析出来了、第一个没等流结束
        const ok = data.tool_calls.length === 2 && data.early.before_stream_end
        return {
          ok,
          durationMs: performance.now() - started,
          data,
          error: ok ? undefined : '要么调用没解析出来，要么等到流结束才给——后者就失去增量执行的意义',
          errorCode: ok ? undefined : 'incremental_tools_contract',
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

  'mcp.oauth': {
    label: 'PKCE + 令牌刷新',
    apiModule: 'src/api/mcp.ts · mcpApi.oauth',
    hitsBackend: true,
    async run(_input, emit) {
      const started = performance.now()
      emit({
        at: now(),
        label: 'mcpApi.oauth()',
        detail: '生成授权 URL → 换令牌 → 拨到过期 → 看自动刷新',
      })
      try {
        const data = await mcpApi.oauth()
        emit({
          at: now(),
          label: 'authorization_url',
          detail: data.authorization_url,
        })
        emit({
          at: now(),
          label: '空 code 换 token',
          detail: data.missing_code_error ?? '没拦住——这是个缺陷',
        })
        emit({
          at: now(),
          label: '过期前后取头',
          detail: `${data.headers_before_expiry.authorization ?? '无'} → ${data.headers_after_refresh.authorization ?? '无'}`,
          data: data.authorization_calls,
        })
        return {
          ok: data.missing_code_error !== null,
          durationMs: performance.now() - started,
          data,
          error: data.missing_code_error === null ? '空 code 没被拦住' : undefined,
          errorCode: data.missing_code_error === null ? 'oauth_no_guard' : undefined,
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        emit({ at: now(), label: '调用失败', detail: message })
        return {
          ok: false,
          durationMs: performance.now() - started,
          error: message,
          errorCode: extractErrorCode(error),
        }
      }
    },
  },

}

/** 取 handler；manifest 里写了不存在的 preset 时，界面要能明确报出来而不是静默空白。 */
export function resolveTester(preset: string): TesterHandler | null {
  return TESTER_REGISTRY[preset] ?? null
}
