/**
 * MCP 接口（Streamable HTTP 传输）。打的是 `sdk/examples/demo_server`，走 `/demo` 代理。
 *
 * **为什么不复用 `demoCall`**，两个原因都是硬约束：
 *
 * 1. `demoCall` 把 `accept` 固定成 `application/json`。MCP 的 Streamable HTTP 要求
 *    客户端同时列出 `application/json` 与 `text/event-stream`（它得准备好接收任意一种），
 *    缺一个后端直接 406。这不是能靠传 init.headers 绕过的——`headers.set` 会覆盖。
 * 2. MCP 是 JSON-RPC 信封，不是 REST。**两类错误必须分开**：
 *    - HTTP 非 2xx / JSON-RPC `error` 段 = 「这次调用本身不成立」（你调错了）；
 *    - `result.isError === true` = 「调用成立但业务失败」（工具跑挂了）。
 *    REST 的「非 2xx 就抛」只覆盖前半段；把后半段也抛出去，面板就没法展示
 *    「工具返回了失败结果」这种正常协议响应，而这恰好是最需要看懂的一类。
 *
 * 所以这里自己发请求，只把「打哪个后端」和「带哪个 token」从 client/demoClient 复用。
 */
import { ApiError, getToken } from './client'
import { DEMO_BASE, demoCall } from './demoClient'

/** 协议版本。与服务端支持集合取交集后固定在最新一版，面板不提供版本切换。 */
export const MCP_PROTOCOL_VERSION = '2025-06-18'

export interface McpTool {
  name: string
  description: string
  inputSchema: Record<string, unknown>
}

export interface McpInitializeResult {
  protocolVersion: string
  capabilities: { tools: { listChanged: boolean } }
  serverInfo: { name: string; version: string }
  instructions?: string
}

export interface McpToolList {
  tools: McpTool[]
}

export interface McpContent {
  type: string
  text: string
}

/** `tools/call` 的结果。**注意 `isError` 不是 HTTP 错误**，见文件头第 2 条。 */
export interface McpCallResult {
  content: McpContent[]
  isError?: boolean
}

/** MCP 客户端探针的结果。`output` 是对端真产出的，不是回显常量。 */
export interface McpClientProbe {
  transport: string
  server: string
  protocol_version: string
  tools: string[]
  input: string
  output: string
  note: string
}

/**
 * JSON-RPC 层错误（对应响应里的 `error` 段）。
 *
 * 单独一个类而不是复用 `ApiError`：`ApiError.status` 装 HTTP 状态码（401/406/…），
 * 而这里是协议错误码（-32601/-32602），两套编号混在一个字段里，
 * 面板上就没法判断「该重发还是该改参数」。
 */
export class McpRpcError extends Error {
  constructor(
    readonly code: number,
    message: string,
  ) {
    super(`JSON-RPC ${code}: ${message}`)
    this.name = 'McpRpcError'
  }
}

/**
 * 请求 id。模块级递增而不是每次从 1 开始：
 * 一次会话里 id 重复会让抓包排错时分不清哪条包对应哪次点击。
 */
let nextId = 1

interface JsonRpcPayload {
  jsonrpc?: string
  id?: number | null
  result?: unknown
  error?: { code?: number; message?: string; data?: unknown }
}

async function rpc<T>(method: string, params: Record<string, unknown> = {}): Promise<T> {
  const id = nextId++
  const headers: Record<string, string> = {
    'content-type': 'application/json',
    // 两个都要有，缺一个 406（服务端按规范强制）
    accept: 'application/json, text/event-stream',
    'mcp-protocol-version': MCP_PROTOCOL_VERSION,
  }
  const token = getToken()
  if (token) headers.authorization = `Bearer ${token}`

  const body = JSON.stringify({ jsonrpc: '2.0', id, method, params })

  let response: Response
  try {
    response = await fetch(`${DEMO_BASE}/mcp`, { method: 'POST', headers, body })
  } catch (cause) {
    // 与 demoClient 同一套提示：网络层抛 TypeError 时界面只有 "Failed to fetch"
    throw new Error(
      `连不上 demo_server（${DEMO_BASE}/mcp）：${(cause as Error).message}。` +
        '确认已运行 `cd sdk && python -m demo_server`',
    )
  }

  const text = await response.text()
  let payload: JsonRpcPayload | string | null = null
  if (text) {
    try {
      payload = JSON.parse(text) as JsonRpcPayload
    } catch {
      // 非 JSON 响应（代理错误页之类）原样交给下面，别吞掉
      payload = text
    }
  }

  if (!response.ok) {
    const record = payload && typeof payload === 'object' ? payload : null
    const detail =
      record?.error?.message ?? (typeof payload === 'string' ? payload : '')
    throw new ApiError(response.status, `HTTP ${response.status} ${detail}`.trim())
  }

  if (payload && typeof payload === 'object' && payload.error) {
    // 传输成功、协议不认：HTTP 200 + error 段，属于「调用本身不成立」
    throw new McpRpcError(
      Number(payload.error.code ?? -32603),
      String(payload.error.message ?? '未知协议错误'),
    )
  }

  return (payload && typeof payload === 'object' ? payload.result : undefined) as T
}

export interface OAuthTokenDto {
  access_token: string
  expires_at: number | null
  refresh_token?: string | null
  scope?: string
}

export interface OAuthProbeResult {
  authorization_url: string
  code_verifier: string
  /** 空 code 换 token 必须被拒；null 就说明「没拦住」是个缺陷 */
  missing_code_error: string | null
  /** 注入的 transport 收到的请求体——证明确实发了一次，且带上了 PKCE */
  authorization_calls: { url: string; body: string; refresh: boolean }[]
  access_token: string
  expires_at: number | null
  headers_before_expiry: Record<string, string>
  headers_after_refresh: Record<string, string>
  refreshed_token: string | null
  note: string
}

export const mcpApi = {
  /**
   * 握手：协商协议版本、拿 capabilities 与 serverInfo。
   *
   * 服务端**不强制**先 initialize 才能 list/call（工具清单装配期就算好了），
   * 但面板仍按真实客户端的顺序走一遍——否则「协议版本协商」这件事永远没被验证过。
   */
  initialize: (clientName = 'apexpilot-workbench', clientVersion = '0.1.0') =>
    rpc<McpInitializeResult>('initialize', {
      protocolVersion: MCP_PROTOCOL_VERSION,
      capabilities: {},
      clientInfo: { name: clientName, version: clientVersion },
    }),

  /** 工具清单。只含 manifest 白名单里的工具，名字是扁平名（不含 `:` 与 `.`）。 */
  listTools: () => rpc<McpToolList>('tools/list'),

  /**
   * 调一个工具。`args` 直接给对象，面板负责把 JSON 文本解析成它。
   *
   * 工具不存在/参数非法 → 抛 `McpRpcError(-32602)`；
   * 工具执行失败 → **正常返回**，`isError === true`。
   */
  callTool: (name: string, args: Record<string, unknown> = {}) =>
    rpc<McpCallResult>('tools/call', { name, arguments: args }),

  /**
   * MCP **客户端**的真跑探针。
   *
   * 不走上面的 `rpc()`：这是一条普通 REST 端点（后端用 SDK 自己起一个内联 stdio
   * server 当对端），不是打本应用的 `/mcp`。所以它也不需要 `accept: text/event-stream`。
   */
  probeClient: async (text = 'hello'): Promise<McpClientProbe> => {
    const headers: Record<string, string> = { 'content-type': 'application/json' }
    const token = getToken()
    if (token) headers.authorization = `Bearer ${token}`

    let response: Response
    try {
      response = await fetch(`${DEMO_BASE}/mcp/client/probe`, {
        method: 'POST',
        headers,
        body: JSON.stringify({ text }),
      })
    } catch (cause) {
      throw new Error(
        `连不上 demo_server（${DEMO_BASE}/mcp/client/probe）：${(cause as Error).message}。` +
          '确认已运行 `cd sdk && python -m demo_server`',
      )
    }

    const raw = await response.text()
    if (!response.ok) {
      throw new ApiError(response.status, `HTTP ${response.status} ${raw}`.trim())
    }
    return JSON.parse(raw) as McpClientProbe
  },

  /**
   * 真跑 MCP 的 OAuth 2.1 授权：PKCE 生成 → 换令牌 → 过期自动刷新。
   *
   * **只有 token 端点那一跳**被注入的 transport 顶替（面板不可能要求用户先去
   * 授权服务器注册客户端）。code_challenge、state、过期判定、刷新都是真逻辑。
   */
  oauth(payload: Record<string, string> = {}) {
    return demoCall<OAuthProbeResult>('/mcp/oauth', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(payload),
    })
  },
}
